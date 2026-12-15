# Usage and safety

## Portfolio demo

Run `python demo.py` for the terminal walkthrough or `python demo.py --gui` to see the same brief in the Knowledge Reader. The demo disables automatic source discovery and uses temporary fictional data. No local model is started.

## Blank application profile

From this folder, open the full app in a new, dedicated profile with:

```powershell
python -m continuity_diary.assistant_desktop --reader-first --profile "$env:LOCALAPPDATA\Continuity Diary Portfolio"
```

Unlike the demo, the full Knowledge Reader can discover local archive or ledger files in Downloads. Use the demo if you do not want it to discover any local sources. Only import files you have permission to use. Keep original exports and back up local data; portable conversation JSON is plaintext. No live connectors or off-device sync are provided.

For optional XLSX and PDF support and the fixture suite, install `python -m pip install -r requirements.txt` in a virtual environment. Run `python -m unittest discover -s tests -v`. The first-party source includes optional local-model and Windows backup modes; testing that those features exist is not the same as verifying a model or backup on your machine.

No project license has been added. Review ownership and licensing before public distribution. Dependencies are installed separately; see [third-party notices](THIRD_PARTY_NOTICES.md).
