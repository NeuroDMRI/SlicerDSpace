#!/usr/bin/env python3
"""Repository-root wrapper for the packaged SlicerDSpace subject CLI."""

from __future__ import annotations

from shared.run_subject_pipeline_cli import _utf8_stdio_on_windows, main


if __name__ == "__main__":
    _utf8_stdio_on_windows()
    raise SystemExit(main())
