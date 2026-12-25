# GEM OS Boot Screen Creator

Visual desktop editor & CLI converter for creating custom **GEM OS** `.gbs` (`GBS1`) boot screens for the **Game Bub (Rev 4)** handheld.

Drop in **any video** (`.mp4`, `.avi`, `.mkv`, `.mov`, `.webm`, `.m4v`, `.flv`, `.wmv`, `.mpg`), **animated GIF/WebP**, **PNG/JPG**, or **folder of PNG frames**, visually crop to 3:2 and trim up to **5 seconds**, check the exact **360×240 Game Bub preview** (15-bit `ARGB1555` video + hardware `PCM1` audio), and export a single ready-to-share `.gbs` file to drop into `/bootscreens/` on your SD card.

---

## Features

- **Any Video Format + Auto Audio Extraction:** Supports `.mp4`, `.avi`, `.mkv`, `.mov`, `.webm`, `.m4v`, `.flv`, `.wmv`, `.mpg`, animated `.gif`/`.webp`, static `.png`/`.jpg`/`.bmp`, and PNG frame sequences.
- **Interactive Visual Crop Box (3:2 Game Bub Aspect Lock):** Drag inside the crop box to pan, drag any corner handle to zoom/crop with automatic **3:2 aspect locking** (or switch to **Full Frame Letterbox** in one click).
- **Visual Timeline Trimmer (5.0-Second Cap):** Drag the cyan **In / Out** handles or slide the whole 5-second window across any long video so your boot screens stay crisp, fast, and hardware-friendly.
- **Exact Game Bub Final Preview (WYSIWYG):** Preview plays the **exact `360×240` `ARGB1555` 15-bit frames** and **exact hardware-conditioned `PCM1` audio** that get packed into your `.gbs` file—what you see and hear is exactly what plays on Game Bub!
- **Hardware-Ready Audio & Compression:** Auto-normalizes volume to `-1 dBFS` with pop-free fade-in/tail-fade, converts to native `PCM1` (`24 kHz mono` default, plus `48 / 16 / 12 kHz` mono or stereo), and packs frames with per-frame `RLE16` compression.
- **Zero-Install Standalone Downloads (Linux & Windows) + Direct macOS Script:** Download **`GemOSBootCreator-x86_64.AppImage`** (Linux) or **`GemOSBootCreator.exe`** (Windows)—everything is bundled inside (Python, Tk UI, Pillow, `ffmpeg`, and drag-and-drop) with zero dependencies to install!

---

## Quick Start (Zero Installs Required!)

### 1. Download for Your OS from [GitHub Releases](../../releases/latest)
- **Linux (`x86_64`):** Download **`GemOSBootCreator-x86_64.AppImage`**, mark it executable (`chmod +x GemOSBootCreator-x86_64.AppImage` or *Properties → Permissions → Allow executing file as program*), and double-click to launch!
- **Windows:** Download **`GemOSBootCreator.exe`** and double-click to launch.
- **macOS (or Python Source):** Download **`gemos-bootcreator.py`**, install `pip install pillow imageio-ffmpeg`, and run `./gemos-bootcreator.py` (opens the visual UI directly).

### 2. Create Your Boot Screen in 4 Easy Steps
1. Drag-and-drop any `.mp4`, `.avi`, `.mkv`, `.mov`, `.webm`, `.gif`, or `.png` onto the window (or click **Open Video / Image...**).
2. **Crop & Frame:** Drag inside the **3:2 crop box** to pan or drag any corner handle to zoom/crop to the Game Bub's exact 3:2 screen ratio (or click **Full Frame**).
3. **Trim:** Drag the cyan timeline handles to select up to **5 seconds** from any video.
4. **Preview & Export:** Click **▶ Play Game Bub Preview** to see and hear the exact `360×240` `ARGB1555` video and normalized `PCM1` audio, then click **Export `.gbs` Boot Screen...**.
5. Drop the `.gbs` file into **`/bootscreens/`** at the root of your Game Bub SD card (rename it to whatever you want it called—GEM OS hides `.gbs` automatically and exports contain zero embedded EXIF/metadata), then pick or live-preview (`X`) it in **Settings › Display & Audio › Boot Screen...**.

### Running from Source (Optional — Python 3.10+)
```bash
pip install -r requirements.txt   # pillow + imageio-ffmpeg (includes bundled ffmpeg!)
./gemos-bootcreator.py            # or: python3 gemos-bootcreator.py [optional_video.mp4]
```

### CLI Mode
```bash
# Convert a 4-second clip starting at 1.5s, center-cropped to 360x240 at up to 30 fps
python3 gemos-bootcreator.py --cli -i intro.mp4 -o my_boot.gbs \
  --start 1.5 --duration 4.0 --fps 30 --fit cover

# Silent boot screen from an MKV or GIF
python3 gemos-bootcreator.py --cli -i clip.mkv -o silent.gbs --no-audio
```

---

## GEM OS Boot Screen Limits & Specs

| Property | Spec / Limit |
| :--- | :--- |
| **Screen Resolution** | `360×240` native (3:2), `ARGB1555` (`RLE16` compressed or raw) |
| **Recommended / Editor Cap** | Up to **5.0 seconds** in the editor (hardware `GBS1` max is `1,200` frames) |
| **Frame Rate** | Up to **30 FPS** hardware zero-drop cap (auto-matches native `24`/`25`/`30` FPS source clips to eliminate judder; wall-clock synced so runtime always matches preview) |
| **Audio (`PCM1` FIFO)** | 16-bit signed PCM, **48 / 24 / 16 / 12 kHz**, mono (recommended) or stereo |
| **Display Name** | Taken directly from your SD card filename (extension hidden; zero embedded EXIF/title metadata) |
| **SD Card Folder** | **`/bootscreens/`** at the root of the SD card (`/sdcard/bootscreens/` on device) |

---

## Testing

```bash
python3 -m unittest discover -s tests -v
```

---

## License

Released under the **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)**—see [LICENSE](LICENSE). Companion tool for [GEM OS](https://github.com/maturin44/GemOS) on Game Bub (Rev 4).
