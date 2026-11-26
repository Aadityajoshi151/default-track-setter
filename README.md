# Default Track Setter

A cross-platform desktop app (macOS · Windows · Linux) for bulk-setting the
**default audio and subtitle tracks** in `.mkv`, `.mp4`, `.m4v` and `.mov`
files, and for **removing languages you don't want**. It never re-encodes.

A separate **🎵 Music Tags** tab edits the metadata and cover art of your music
files. It works entirely offline.

![rows of files with clickable track chips](docs/screenshot.png)

## Using it

1. Open a folder with **📂 Open folder** (Ctrl/⌘ O), or drag a folder onto the window.
   Turn on **Include subfolders** to scan a whole series.
2. Each file is listed with its tracks shown as chips:
   - **Click a chip** to make that track the default (★). Under Subs, **None** means no default subtitle.
   - **Untick a chip's checkbox** to remove that track. A file always keeps at least one audio track.
   - Pending changes get an orange outline. **↺ Reset** undoes them for that file.
3. Bulk tools (side panel). They apply to the **ticked files**, or to all files if none are ticked:
   - **⇉ To all** (on any row) copies that file's choices to the other files.
     Tracks are matched by **language**, then SDH/forced/commentary/title, so it
     works even when track order differs between episodes.
   - **Set default by language**: e.g. audio = Japanese, subtitle = English (full / forced / SDH).
   - **Keep only these languages**: untick languages and press *Apply filter*.
     A file whose audio is all in unticked languages keeps its audio, and gets a ⚠ note.
4. Press **Apply changes** (Ctrl/⌘ Enter). You get a summary first, then
   progress for each file. Errors appear on the row and in the 📝 Log.

**A−/A+** (Ctrl −/+) changes the text size, and the setting is remembered.

## Music Tags tab

Switch to **🎵 Music Tags** at the top of the window. It works on
MP3, FLAC, M4A/M4B (AAC and ALAC), Ogg Vorbis, Opus, WAV, AIFF and WMA.

1. Open a folder (Ctrl/⌘ O) or drag one onto the window. **Include subfolders**
   scans a whole library.
2. Select one or more files in the table (Shift/Ctrl-click, Ctrl/⌘ A for all).
   The panel on the right edits **title, artist, album, album artist, year,
   track, disc, genre, composer and comment**.
   - With several files selected, a field whose values differ shows
     *‹different values›*. It's left alone unless you type in it. Whatever you
     type is set on every selected file. **✕** clears the field on all of them.
   - Separate multiple values with `;` (e.g. `Artist A; Artist B`).
   - Track and disc take `3` or `3/12`.
   - You can also double-click a cell in the table to edit it.
3. **Cover art**: **Replace…** (or drop an image on the box) sets a new front
   cover on the selected files. **Export…** saves it, and **Remove** deletes it.
   JPEG and PNG are stored as they are. Other formats (WebP, BMP, …) are converted.
   Replace and Remove act on every embedded image. WMA files can't have cover art.
4. Edited cells turn orange. Press **Save changes** (Ctrl/⌘ S). **↺ Revert
   selected** and **↺ Reset all** discard pending edits.

Tags are written in place with [mutagen](https://mutagen.readthedocs.io/).
Only the fields you changed are touched, the audio data is never rewritten,
and ID3v2.3 files stay v2.3. WMA files store the track number only, not the total.

## How files are changed

| Change | MKV | MP4 / M4V / MOV |
|---|---|---|
| Defaults only | `mkvpropedit`, in place, instant | `ffmpeg -c copy` → temp file → swap |
| Tracks removed | `mkvmerge` → temp file → swap | `ffmpeg -map` → temp file → swap |

A rewritten file is **checked before it replaces the original**. The app re-probes
it and confirms the video, audio and subtitle counts. If anything fails or you
cancel, the original is left untouched. Forced and SDH flags, chapters,
attachments and tags are kept.

## Updates

At startup the app checks GitHub Releases for a newer version (turn this off in
**⬆ Updates**). When one is found, the **⬆ Updates** dialog shows the release notes
and three choices:

- **Update now** downloads the build for your system and checks it against GitHub's
  SHA-256 checksum. It then closes the app, swaps in the new version and reopens
  it. If you have unsaved changes, you're asked first.
- **Skip this version** stops the startup reminder for that release.
- **Release page** opens it in your browser.

Click **⬆ Updates** any time to check by hand. Self-update needs write access to
the app's folder. When running from source, use `git pull`.

## Requirements

- Python 3.9+ and `pip install PySide6 mutagen` (not needed if you use a prebuilt binary)
- **ffmpeg** and **MKVToolNix** for the video tab. The app can install and update these for you (see below).
  The Music Tags tab doesn't need them.

### Installing and updating ffmpeg and MKVToolNix from the app

If either is missing at startup, the **Dependencies** window opens. You can
open it any time with **🧰 Dependencies** on the toolbar. It shows each tool's
version and location, with **Install missing** and **Update** buttons that use
your system's package manager:

| OS | Package manager | Notes |
|---|---|---|
| macOS | Homebrew | If Homebrew itself is missing, **Open in Terminal** runs the official installer (it needs your password) |
| Windows | winget | Windows may show a UAC prompt for MKVToolNix |
| Debian/Ubuntu | apt | Asks for your password through the system's graphical prompt (`pkexec`) |
| Fedora | dnf | Falls back to `ffmpeg-free` if RPM Fusion isn't enabled |
| Arch | pacman | Install only; to update, run a full `sudo pacman -Syu` |
| openSUSE | zypper | |

If the app can't run a command itself, it shows the exact command to copy
and run. Update only upgrades copies the package manager installed. A
manually downloaded ffmpeg is left alone.

To install by hand instead:

| OS | Command |
|---|---|
| macOS | `brew install ffmpeg mkvtoolnix` |
| Windows | `winget install Gyan.FFmpeg MoritzBunkus.MKVToolNix` |
| Debian/Ubuntu | `sudo apt install ffmpeg mkvtoolnix` |

The app looks on `PATH` and also in the usual install locations (Homebrew,
`C:\Program Files\MKVToolNix`, WinGet, Scoop, Chocolatey), so it can find them
even when launched from Finder. On Windows it also re-reads PATH from the
registry, so a fresh install is picked up without restarting.

## Run from source

```bash
pip install -r requirements.txt
python3 default_track_setter.py            # or: python3 default_track_setter.py /path/to/folder
```

On Linux, Qt may also need `sudo apt install libxcb-cursor0`.

## Building standalone apps

**On GitHub:** push a tag (`git tag v1.1.0 && git push --tags`) or run the
*Build* workflow by hand from the Actions tab. It builds Windows (x64),
macOS (Apple Silicon) and Linux (x64) packages and attaches them to a GitHub
Release.
The tag sets the app's version (`v1.1.0` → 1.1.0), which is what the update
check compares against. Tags must be plain `vX.Y.Z`.

**Locally**, on the OS you want to build for:

```bash
pip install -r requirements.txt pyinstaller
pyinstaller --noconfirm default_track_setter.spec
# → dist/DefaultTrackSetter/  (and dist/Default Track Setter.app on macOS)
```

The builds don't include ffmpeg or MKVToolNix, so install those as shown above.
The macOS app isn't signed. The first time, right-click it and choose **Open**, or run
`xattr -dr com.apple.quarantine "Default Track Setter.app"`.
