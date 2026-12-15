"""Run the fictional portfolio walkthrough without personal data or a model."""
import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from continuity_diary.assistant_store import AssistantStore
from continuity_diary.brief import CLOSED, CURRENT, SUPERSEDED, TASKS, build_brief, render_brief
from continuity_diary.personal_assistant import PersonalAssistant


def run_demo(path):
    app = PersonalAssistant(path, None)
    try:
        app.dispatch("We decided the Cedar Observatory access route will use the north gate.")
        app.dispatch("I need to submit the Cedar Observatory permit by 2027-01-15.")
        initial = app.dispatch("Where did we leave that Observatory access route?")
        assert "north gate" in initial["answer"]
        assert initial["details"]["metrics"]["inference_calls"] == 0
        app.dispatch("Actually, the Cedar Observatory access route will use the east gate instead.",
                     initial["thread"])
        app.dispatch("I submitted the Cedar Observatory permit.", initial["thread"])
    finally:
        app.close()

    app = PersonalAssistant(path, None)
    try:
        current = app.dispatch("Where did we leave that Observatory access route?")
        assert current["thread"] != initial["thread"]
        assert "east gate" in current["answer"]
        assert current["details"]["metrics"]["inference_calls"] == 0
        assert not any(event["state"] == "open" for event in app.store.events())

        reader = AssistantStore.read_existing(path)
        brief = build_brief(None, (), "Cedar Observatory", continuity=lambda: reader)
        assert not any(item.section == TASKS for item in brief.entries)
        for section, phrase in ((CURRENT, "east gate"), (SUPERSEDED, "north gate"),
                                (CLOSED, "submitted the Cedar Observatory permit")):
            item = next(item for item in brief.entries if item.section == section and phrase in item.text)
            assert reader.get_turn(item.citation.message_id) is not None
            if section == SUPERSEDED:
                assert item.related_citation
        return render_brief(brief)
    finally:
        app.close()


def open_reader(profile, smoke=False):
    from continuity_diary.desktop import App

    path = profile / "fictional.sqlite3"
    reader = App(autoload=False, config_path=profile / "reader.json",
                 continuity=lambda: AssistantStore.read_existing(path))
    reader.query.set("Cedar Observatory")
    if smoke:
        reader.withdraw()
    try:
        reader.run_brief()
        if not smoke:
            reader.mainloop()
            return
        import time
        deadline = time.monotonic() + 8
        while reader.brief is None and time.monotonic() < deadline:
            reader.update()
            time.sleep(0.03)
        rendered = reader.brief_reader.get("1.0", "end").lower()
        assert "east gate" in rendered and "north gate" in rendered and "submitted" in rendered
        assert reader.config_path.parent == profile and not reader.source_paths and reader.db is None
        print("PASS: Windows Knowledge Reader rendered the fictional brief with no external sources.")
    finally:
        try:
            reader.destroy()
        except Exception as err:
            import tkinter as tk
            if not isinstance(err, tk.TclError):
                raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--gui", action="store_true", help="Open the demo in the Knowledge Reader.")
    mode.add_argument("--smoke-ui", action="store_true", help="Check rendering in a hidden Tk window.")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="continuity-fictional-") as root:
        profile = Path(root)
        brief = run_demo(profile / "fictional.sqlite3")
        if args.gui or args.smoke_ui:
            open_reader(profile, smoke=args.smoke_ui)
        else:
            print(brief)
            print("PASS: current and superseded decisions, completed task, citations, zero model calls.")


if __name__ == "__main__":
    main()
