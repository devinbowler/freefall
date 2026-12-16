@echo off
rem Starts Voice Pilot in the background (look for the microphone icon near the clock).
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0VoicePilot.pyw"
