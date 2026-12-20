# -*- coding: utf-8 -*-
"""由 Windows 计划任务调用：到点直接用 SAPI 念提醒（主程序没开也能响）。"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
STORE = os.path.join(HERE, "memory", "reminders.json")


def speak(text):
    try:
        import comtypes
        import comtypes.client

        comtypes.CoInitialize()
        voice = comtypes.client.CreateObject("SAPI.SpVoice")
        voices = voice.GetVoices()
        for i in range(voices.Count):
            if "huihui" in voices.Item(i).GetDescription().lower():
                voice.Voice = voices.Item(i)
                break
        voice.Rate = 0
        voice.Volume = 100
        voice.Speak(text)
        return
    except Exception:
        pass
    try:
        import subprocess

        ps = ("Add-Type -AssemblyName System.Speech;"
              "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
              "$s.Speak('%s')" % text.replace("'", "''"))
        subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, timeout=30)
    except Exception:
        pass


def main():
    rid = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        with open(STORE, "r", encoding="utf-8") as f:
            items = json.load(f)
    except Exception:
        return
    rec = next((r for r in items if str(r.get("id")) == rid), None)
    if not rec or rec.get("fired"):
        return
    if float(rec["due"]) - time.time() > 120:
        return  # 提前触发（时钟误差/手动运行）不响
    rec["fired"] = True
    try:
        with open(STORE, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    task = rec.get("task", "到点了")
    speak("到点了。" if task == "到点了" else "到点了，%s去呗。" % task)


if __name__ == "__main__":
    main()
