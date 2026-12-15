"""Optional in-process Windows dictation. The transcript stays a draft."""
from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path

SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Speech
$found = @([System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers())
if ($found.Count -eq 0) { throw 'No Windows desktop speech recognizer is installed.' }
$locale = [System.Globalization.CultureInfo]::CurrentUICulture.Name
$recognizer = $found | Where-Object { $_.Culture.Name -eq $locale } | Select-Object -First 1
if (!$recognizer) { $recognizer = $found[0] }
$engine = [System.Speech.Recognition.SpeechRecognitionEngine]::new($recognizer)
try {
  $engine.LoadGrammar([System.Speech.Recognition.DictationGrammar]::new())
  $engine.EndSilenceTimeout = [TimeSpan]::FromMilliseconds(850)
  if ($env:CONTINUITY_VOICE_TEST_WAV) { $engine.SetInputToWaveFile($env:CONTINUITY_VOICE_TEST_WAV) }
  else { $engine.SetInputToDefaultAudioDevice() }
  $result = $engine.Recognize([TimeSpan]::FromSeconds(7))
  if ($result) { @{text=$result.Text} | ConvertTo-Json -Compress }
  else { @{text=''} | ConvertTo-Json -Compress }
} finally { $engine.Dispose() }
"""


def transcribe_once(wave_fixture=None):
    if os.name != "nt":
        raise OSError("Optional dictation requires an installed Windows desktop speech recognizer.")
    system_root = Path(os.environ.get("SystemRoot", "C:/Windows"))
    powershell = system_root / "System32/WindowsPowerShell/v1.0/powershell.exe"
    env = dict(os.environ)
    env.pop("CONTINUITY_VOICE_TEST_WAV", None)
    if wave_fixture is not None:
        env["CONTINUITY_VOICE_TEST_WAV"] = str(wave_fixture)
    encoded = base64.b64encode(SCRIPT.encode("utf-16le")).decode("ascii")
    try:
        result = subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                                input=b"", capture_output=True, timeout=20, env=env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise OSError("Windows dictation is unavailable. Check the desktop recognizer and microphone access.")
        return json.loads(result.stdout.decode("utf-8-sig"))["text"]
    except subprocess.TimeoutExpired as exc:
        raise OSError("Dictation ended after the listening time limit.") from exc
