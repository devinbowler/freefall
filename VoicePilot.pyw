"""Starts Voice Pilot without a console window. Run with .venv\\Scripts\\pythonw.exe."""
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

from voicepilot.app import main  # noqa: E402

sys.exit(main())
