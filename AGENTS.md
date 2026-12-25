# GemOS-BootCreator Agent Guidelines

- `__version__` in `gemos-bootcreator.py` is the single source of truth for the app version (window title, `--version`, and GitHub Release tag `v<__version__>`). Bump `__version__` when cutting a new release.
- Run the unit test suite before committing changes to `gemos-bootcreator.py`:
  ```bash
  python3 -m unittest discover -s tests -v
  ```
- Keep exported `.gbs` files 100% compliant with GEM OS's `GBS1` binary format (`360x240`, `ARGB1555` raw or `RLE16`, `1..60` FPS, `1..1200` frames, `48/24/16/12 kHz` 16-bit signed PCM mono/stereo, 64-byte header + 12-byte frame table) and enforce the `MAX_CLIP_SECONDS = 5.0` visual editor trim cap so boot intros stay snappy on Game Bub hardware.
- Whenever `gemos-bootcreator.py` (or `.github/workflows/release.yml`) is updated on `main`, `.github/workflows/release.yml` automatically runs unit tests, builds standalone `GemOSBootCreator-x86_64.AppImage` (Linux) and `GemOSBootCreator.exe` (Windows) with bundled `ffmpeg` and drag-and-drop, and publishes a GitHub Release (`v<__version__>`).
- Do not build a Linux binary with PyInstaller and rename it to `.exe`—`GemOSBootCreator.exe` must be compiled on Windows.
- License: GNU General Public License v3.0 or later (`GPL-3.0-or-later`).
