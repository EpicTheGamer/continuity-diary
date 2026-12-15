# Portfolio verification

Windows, December 15, 2026. Tested the separate portfolio copy, not the personal workspace.

| Check | Result |
| --- | --- |
| Fictional demo without optional dependencies or model | Passed. A new session recovered the current route, kept the old decision as superseded, and left the completed obligation out of pending work. Each entry resolved to a stored source turn. Both retrieval queries made zero inference calls. |
| Native Windows Knowledge Reader | Passed. The same fictional brief rendered in a real, hidden Tk window. No archive or ledger was auto-loaded; the demo used a temporary SQLite store. |
| Automated portfolio fixture suite | 81 passed. Optional XLSX and PDF dependencies came from the original release's pinned vendor copies during testing, not from an existing personal profile. The repository lists them in `requirements.txt` for separate installation. |

The portfolio package copies v0.15.0 application source and a subset of its fixture tests. It does not include private-source test harnesses or claim to reproduce the full active release's 86-test run. No personal export, model handoff, online access, or remote sync was tested as part of this portfolio run.

## Reproduce

```powershell
python demo.py
python demo.py --smoke-ui
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

Before public distribution, review ownership and license choice, plus the Git history and metadata. No public release or open-source license is implied by this package.
