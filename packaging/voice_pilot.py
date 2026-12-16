"""Entry point of the packaged app (see packaging/voice_pilot.spec)."""
import sys

from voicepilot.app import main

if __name__ == "__main__":
    sys.exit(main())
