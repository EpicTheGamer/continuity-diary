# Continuity Diary

**v0.17.1 portfolio source** · Windows desktop · Python 3.11+ with Tk

Continuity Diary turns a ChatGPT data export into a private, searchable SQLite archive. **Ask archive** uses earlier conversations to recover recorded decisions, changes, follow-ups, and unresolved questions. Search, answers, and briefs work locally without an AI model or account connection.

## Import your conversations

1. Request your data export in ChatGPT and download the ZIP. Keep the original export as a backup.
2. On Windows with Python 3.11 or later and Tk, double-click `START_CONTINUITY_DIARY.bat`.
3. Select **Import ChatGPT export** and choose the ZIP. You can also select an extracted folder containing `conversations.json` or `conversations-*.json`, or choose one conversation JSON file directly.
4. Select **Create archive** and choose where to save your SQLite file. The app opens it after a successful import and remembers it for next time.
5. Enter a distinctive topic, name, or phrase and select **Search**. Select a conversation to read it with Markdown formatting, or switch to **Original text** to see the text before formatting.
6. Enter a natural question or a distinctive topic and choose **Ask archive**. Use quotation marks around an exact conversation title if several threads use the same subject. A follow-up such as “What did I need to do next there?” can reuse the named conversation in the same window. Select a numbered source to open its evidence. **Export answer** saves the visible answer and its citations as Markdown. The **Build brief** view still exports excerpts separately.

Use **Open archive** to browse a compatible Continuity Diary SQLite file in read-only mode. To add another export, open that archive, then choose **Import ChatGPT export → Update open archive**. Identical conversations are skipped and older versions remain available as historical export objects. Keep the original export if you need attachments or other data outside the conversation records.

## Try the fictional demo

Select **Try fictional demo** or run `START_CONTINUITY_DIARY.bat --demo`. Try “What did we decide about admission for Harbor Lantern, and how many people came?” Then ask “Did we send the Harbor Lantern venue map and collect the printed signs?” The six fictional conversations are imported into a separate temporary archive.

The first question should report free, walk-in admission, distinguish the 48-seat capacity from the unknown turnout, and cite the original fictional attendance conversation. Open the numbered source, return to the answer, and choose **Export answer** to save the same answer and citations as Markdown.

## Evidence and privacy

An archived statement records what was said at the time. The answer identifies explicit replacements and matching completion reports, and preserves unresolved conflict. Some questions need a clearer topic or stronger evidence. The Reader does not treat an archived assistant suggestion as an established decision. Optional local model suggestions still appear separately and cannot change an answer or mark a task complete. Enable them with an already installed Ollama model using `START_CONTINUITY_DIARY.bat --ollama-model MODEL`.

Your archive contains your conversation text. Store it where you would keep any other private file. v0.17 settings are separate under `%LOCALAPPDATA%\Continuity Diary\Continuity Reader`. Open your existing compatible SQLite file to reuse it without importing again. Reader answers do not edit the archive or automatically capture new ChatGPT conversations.

For a slow or failed operation, open **Help → View local diagnostics**. The Reader records the build, operation, timings, counts, and outcome in a bounded local log. It omits query text, archive paths, and conversation content.

## Reproduce the package checks

From the repository root, run `python -m unittest discover -s tests`. The included tests use fictional or synthetic inputs. The core demo needs only Python with Tk. The optional XLSX/PDF readers are listed in [requirements.txt](requirements.txt); the separately verified Windows ZIP bundles them and their licenses, but the Git repository does not. No account or model is needed for the core demo.

[Design and limitations](docs/DESIGN.md) · [Verification results](VERIFICATION.md) · [Third-party notices](THIRD_PARTY_NOTICES.md)
