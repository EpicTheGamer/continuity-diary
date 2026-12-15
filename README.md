# Continuity Diary

**Pick up a project without rereading every conversation.** Continuity Diary is a local Windows application that recovers earlier context, shows which decisions still stand, and tracks tasks without keeping completed work on the to-do list.

I designed it because useful decisions often come up while thinking out loud across several chats. The problem wasn't saving more notes. It was knowing what was current, why it changed, and what still needed action. The design keeps original source records separate from current state, links each claim back to its source, and leaves ambiguous updates for review. Development was AI-assisted; I defined the requirements, drew the boundary between retrieval and generation, and set the acceptance tests.

## Try the fictional demo

Use Python 3.11+ on Windows. The demo needs no account, network access, model, or real conversation export. Viewing it in the Windows Knowledge Reader requires Tk, which is usually included in the Windows Python installer.

```powershell
python demo.py
python demo.py --gui
```

The fictional Cedar Observatory project switched from the **north gate** to the **east gate**, and its permit was submitted. The demo starts a fresh session and reconstructs that result: east gate is current, north gate is superseded, and the completed permit is no longer pending. The brief includes links back to each source record. The demo builds its data in a temporary folder and does not look for your personal archive or open your existing profile.

## What the application does

- **Archive and retrieval:** imports explicitly selected ChatGPT export files into local SQLite, with the original conversation objects and their versions kept separately from the search index.
- **Continuity:** the Knowledge Reader builds cited briefs; the workspace records explicit decisions, obligations and completions. When the evidence is ambiguous or missing, the system can ask for clarification instead of treating it as confirmed.
- **Optional synthesis:** a local model can help write responses, but is not required for the demo or the core workflow. The full application has no automatic phone-to-desktop sync.

This is a portfolio copy of v0.15.0. See [usage and safety notes](docs/USAGE.md) for the application, optional dependencies, and testing, and [verification](VERIFICATION.md) for the checks performed. No personal archives, notes, credentials, profile data, or model files are included.
