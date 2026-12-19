"""Entry point for Victoria 3 Real-Time Voice Assistant."""

from __future__ import annotations

import argparse
from pathlib import Path

from src.config import load_config
from src.ui import Vic3AssistantApp


def main() -> None:
    parser = argparse.ArgumentParser(description="Victoria 3 Real-Time Voice Assistant (Antigravity Helium)")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional path to custom config.json",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Run with a mock Helium backend (for testing UI/voice without `agy`)",
    )
    args = parser.parse_args()

    cfg = load_config(args.config)
    app = Vic3AssistantApp(cfg=cfg, mock_mode=args.mock)
    app.mainloop()


if __name__ == "__main__":
    main()
