# Continuity Diary v0.16.1

Continuity Diary turns a ChatGPT data export into a private, searchable SQLite archive. Use it to pick up an old project, recover a decision, or find what someone said they would do. The archive, search, and brief features work locally with no AI model or account connection.

## Import your conversations

1. Request your data export in ChatGPT and download the ZIP. Keep the original export as a backup.
2. On Windows with Python 3.11 or later and Tk, double-click `START_CONTINUITY_DIARY.bat`.
3. Select **Import ChatGPT export** and choose the ZIP. You can also select an extracted folder containing `conversations.json` or `conversations-*.json`, or choose one conversation JSON file directly.
4. Select **Create archive** and choose where to save your SQLite file. The app opens it after a successful import and remembers it for next time.
5. Enter a distinctive topic, name, or phrase and select **Search**. Select a conversation to read it with Markdown formatting, or switch to **Original text** to see the text before formatting.
6. Select **Build brief** for a short view of recorded decisions, changes, questions, and action or completion statements. Select a numbered reference to open its evidence. From the evidence tab you can jump to the cited conversation.

Use **Open archive** to browse a compatible Continuity Diary SQLite file in read-only mode. To add another export, open that archive, then choose **Import ChatGPT export → Update open archive**. Identical conversations are skipped and older versions remain available as historical export objects. Keep the original export if you need attachments or other data outside the conversation records.

## Try the fictional demo

Select **Try fictional demo** on the home screen or run `START_CONTINUITY_DIARY.bat --demo`. The app imports six made-up conversations and opens a brief on the Harbor Lantern exhibition. Follow the venue change, check which tasks were reported complete, and see what the team was still unsure about. Select a source to read the whole conversation, including formatted lists, tables, and code. The temporary archive is separate from any personal archive. The same fictional export is in `continuity_diary/static/demo-conversations.json` if you want to practice importing it yourself.

## Evidence and privacy

An archived statement records what was said at the time. A brief flags when the archive cannot establish what is current. Model suggestions appear separately and cannot change a decision, mark a task complete, or add a source. To enable them with an already installed local model, run `START_CONTINUITY_DIARY.bat --ollama-model MODEL`. Use `--ollama-models PATH` if the local models are stored outside Ollama's standard directory, then select **Suggest evidence links** in the app.

Your archive contains your conversation text. Store it where you would keep any other private file. Settings are stored per Windows account under `%LOCALAPPDATA%\Continuity Diary\Archive`. Conversation data stays local. The application does not download models or contact ChatGPT.

For a slow or failed operation, open **Help → View local diagnostics**. The Reader records the build, operation, timings, counts, and outcome in a bounded local log. It omits query text, archive paths, and conversation content.

## Verify the release

The demo requires only Python 3.11+ with Tk. For optional XLSX/PDF support and to run all portfolio tests, install the dependencies from `requirements.txt` in a virtual environment. Then run `python -m unittest discover -s tests -v`. No real export or model is required for these tests.

[Verified results and known limits](VERIFICATION.md) | [Usage and data boundaries](docs/USAGE.md)
