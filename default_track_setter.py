#!/usr/bin/env python3
"""
Default Track Setter — cross-platform GUI for bulk-editing default audio /
subtitle tracks and stripping unwanted languages from .mkv / .mp4 / .m4v / .mov,
plus a separate Music Tags tab for editing music metadata and cover art.

    pip install PySide6 mutagen
    python3 default_track_setter.py [folder]

Needs ffmpeg (ffprobe + ffmpeg) and MKVToolNix (mkvmerge + mkvpropedit).
Music tags are written in place with mutagen (no external tools, nothing online).

How changes are written
  * MKV, defaults only      → mkvpropedit, in place, instant
  * MP4/MOV, defaults only  → ffmpeg -c copy to a temp file, verified, swapped in
  * Any track removal       → mkvmerge (MKV) / ffmpeg -map (MP4) to a temp file,
                              verified, swapped in. Stream copy, never re-encodes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

APP_NAME = "Default Track Setter"
APP_ID = "DefaultTrackSetter"
VERSION = "1.0.0"          # the Build workflow overwrites this from the release tag
GITHUB_REPO = "Aadityajoshi151/default-track-setter"

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".mov"}
TMP_TAG = ".dts-tmp"

IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"

# ═════════════════════════════════════════════════════════════════════════════
#  Languages
# ═════════════════════════════════════════════════════════════════════════════

LANG_NAMES = {
    "eng": "English", "jpn": "Japanese", "spa": "Spanish", "fra": "French",
    "deu": "German", "ita": "Italian", "por": "Portuguese", "rus": "Russian",
    "zho": "Chinese", "kor": "Korean", "ara": "Arabic", "hin": "Hindi",
    "ben": "Bengali", "tam": "Tamil", "tel": "Telugu", "mar": "Marathi",
    "urd": "Urdu", "pan": "Punjabi", "guj": "Gujarati", "kan": "Kannada",
    "mal": "Malayalam", "tur": "Turkish", "pol": "Polish", "nld": "Dutch",
    "swe": "Swedish", "nor": "Norwegian", "nob": "Norwegian Bokmål",
    "dan": "Danish", "fin": "Finnish", "ces": "Czech", "ell": "Greek",
    "heb": "Hebrew", "tha": "Thai", "vie": "Vietnamese", "ind": "Indonesian",
    "msa": "Malay", "fil": "Filipino", "tgl": "Tagalog", "ukr": "Ukrainian",
    "ron": "Romanian", "hun": "Hungarian", "bul": "Bulgarian", "hrv": "Croatian",
    "srp": "Serbian", "slk": "Slovak", "slv": "Slovenian", "cat": "Catalan",
    "fas": "Persian", "est": "Estonian", "lav": "Latvian", "lit": "Lithuanian",
    "isl": "Icelandic", "nep": "Nepali", "sin": "Sinhala", "ori": "Odia",
    "asm": "Assamese", "san": "Sanskrit", "zxx": "No linguistic content",
    "mul": "Multiple", "und": "Undefined",
}
# Bibliographic (B) codes → terminology (T) codes, so "fre" and "fra" group together
LANG_ALIASES = {
    "fre": "fra", "ger": "deu", "chi": "zho", "dut": "nld", "cze": "ces",
    "gre": "ell", "rum": "ron", "slo": "slk", "per": "fas", "may": "msa",
    "ice": "isl", "arm": "hye", "baq": "eus", "bur": "mya", "geo": "kat",
    "mac": "mkd", "mao": "mri", "tib": "bod", "wel": "cym", "alb": "sqi",
}
# ISO 639-1 → 639-2/T for files tagged with two-letter codes
LANG_2TO3 = {
    "en": "eng", "ja": "jpn", "es": "spa", "fr": "fra", "de": "deu", "it": "ita",
    "pt": "por", "ru": "rus", "zh": "zho", "ko": "kor", "ar": "ara", "hi": "hin",
    "bn": "ben", "ta": "tam", "te": "tel", "mr": "mar", "ur": "urd", "pa": "pan",
    "gu": "guj", "kn": "kan", "ml": "mal", "tr": "tur", "pl": "pol", "nl": "nld",
    "sv": "swe", "no": "nor", "nb": "nob", "da": "dan", "fi": "fin", "cs": "ces",
    "el": "ell", "he": "heb", "th": "tha", "vi": "vie", "id": "ind", "ms": "msa",
    "uk": "ukr", "ro": "ron", "hu": "hun", "bg": "bul", "hr": "hrv", "sr": "srp",
    "sk": "slk", "sl": "slv", "ca": "cat", "fa": "fas",
}


def norm_lang(code: str | None) -> str:
    c = (code or "").strip().lower()
    if not c:
        return "und"
    c = re.split(r"[-_]", c)[0]
    if len(c) == 2:
        c = LANG_2TO3.get(c, c)
    return LANG_ALIASES.get(c, c)


def lang_name(code: str) -> str:
    return LANG_NAMES.get(code, code)


def lang_label(code: str) -> str:
    name = lang_name(code)
    return f"{name} ({code})" if name != code else code


# ═════════════════════════════════════════════════════════════════════════════
#  External tools
# ═════════════════════════════════════════════════════════════════════════════

def _candidate_dirs() -> list[Path]:
    dirs: list[Path] = []
    if getattr(sys, "frozen", False):            # tools dropped next to the binary
        dirs.append(Path(sys.executable).resolve().parent)
    if IS_MAC:
        # Apps launched from Finder don't inherit the shell PATH
        dirs += [Path("/opt/homebrew/bin"), Path("/usr/local/bin"), Path("/opt/local/bin")]
        dirs += sorted(Path("/Applications").glob("MKVToolNix*.app/Contents/MacOS"), reverse=True)
    elif IS_WIN:
        for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
            base = os.environ.get(var)
            if base:
                dirs += [Path(base) / "MKVToolNix", Path(base) / "ffmpeg" / "bin"]
        local = os.environ.get("LOCALAPPDATA")
        if local:
            wg = Path(local) / "Microsoft" / "WinGet"
            dirs.append(wg / "Links")
            # winget's portable ffmpeg lands in Packages\Gyan.FFmpeg_*\ffmpeg-*\bin
            dirs += sorted((wg / "Packages").glob("Gyan.FFmpeg*/*/bin"), reverse=True)
        dirs += [Path.home() / "scoop" / "shims",
                 Path(r"C:\ProgramData\chocolatey\bin"), Path(r"C:\ffmpeg\bin")]
    else:
        dirs += [Path("/usr/bin"), Path("/usr/local/bin"), Path("/snap/bin"),
                 Path.home() / ".local" / "bin"]
    return dirs


def find_tool(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    exe = name + (".exe" if IS_WIN else "")
    for d in _candidate_dirs():
        c = d / exe
        if c.is_file() and os.access(c, os.X_OK):
            return str(c)
    return None


TOOL_NAMES = ("ffprobe", "ffmpeg", "mkvmerge", "mkvpropedit")
TOOLS: dict[str, str | None] = {}


def _windows_registry_path() -> list[str]:
    """Current system+user PATH from the registry (picks up installs made after launch)."""
    out: list[str] = []
    try:
        import winreg
    except ImportError:
        return out
    for hive, key in ((winreg.HKEY_LOCAL_MACHINE,
                       r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                      (winreg.HKEY_CURRENT_USER, "Environment")):
        try:
            with winreg.OpenKey(hive, key) as k:
                val, _ = winreg.QueryValueEx(k, "Path")
            out += [os.path.expandvars(p) for p in str(val).split(";") if p]
        except OSError:
            pass
    return out


def augment_path():
    """Append well-known tool dirs to PATH (GUI launches often get a minimal PATH)."""
    cur = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    extra = [str(d) for d in _candidate_dirs() if d.is_dir()]
    if IS_WIN:
        extra += _windows_registry_path()
    add = [d for d in dict.fromkeys(extra) if d not in cur]
    if add:
        os.environ["PATH"] = os.pathsep.join(cur + add)


def detect_tools() -> list[str]:
    """Fill TOOLS; return list of missing tool names."""
    augment_path()
    for n in TOOL_NAMES:
        TOOLS[n] = find_tool(n)
    return [n for n in TOOL_NAMES if not TOOLS[n]]


_POPEN_KW: dict = {}
if IS_WIN:
    _POPEN_KW["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def run_cmd(args: list[str], timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, **_POPEN_KW)


# ═════════════════════════════════════════════════════════════════════════════
#  Dependency install / update
# ═════════════════════════════════════════════════════════════════════════════

PKG_TOOLS = {"ffmpeg": ("ffprobe", "ffmpeg"), "mkvtoolnix": ("mkvmerge", "mkvpropedit")}
WINGET_IDS = {"ffmpeg": "Gyan.FFmpeg", "mkvtoolnix": "MoritzBunkus.MKVToolNix"}
LINUX_PKGS = {   # manager → package name per dependency
    "apt-get": {"ffmpeg": "ffmpeg", "mkvtoolnix": "mkvtoolnix"},
    "dnf":     {"ffmpeg": "ffmpeg", "mkvtoolnix": "mkvtoolnix"},
    "pacman":  {"ffmpeg": "ffmpeg", "mkvtoolnix": "mkvtoolnix-cli"},
    "zypper":  {"ffmpeg": "ffmpeg", "mkvtoolnix": "mkvtoolnix"},
}
MANAGER_NAMES = {"brew": "Homebrew", "winget": "winget", "apt-get": "APT",
                 "dnf": "DNF", "pacman": "pacman", "zypper": "zypper"}
BREW_INSTALL = ('/bin/bash -c "$(curl -fsSL '
                'https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"')
MANUAL_LINKS = ("ffmpeg: https://ffmpeg.org/download.html\n"
                "MKVToolNix: https://mkvtoolnix.download/downloads.html")


def tool_version(name: str) -> str:
    path = TOOLS.get(name)
    if not path:
        return ""
    flag = "-version" if name in ("ffmpeg", "ffprobe") else "--version"
    try:
        r = run_cmd([path, flag], timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return "?"
    first = ((r.stdout or r.stderr).strip().splitlines() or [""])[0]
    m = re.search(r"version\s+(\S+)", first) or re.search(r"\bv(\d[\w.\-]*)", first)
    return m.group(1) if m else (first[:40] or "?")


def missing_packages(missing_tools) -> list[str]:
    return [p for p, ts in PKG_TOOLS.items() if set(ts) & set(missing_tools)]


def detect_manager() -> str | None:
    if IS_MAC:
        return "brew" if find_tool("brew") else None
    if IS_WIN:
        return "winget" if find_tool("winget") else None
    for m in ("apt-get", "dnf", "pacman", "zypper"):
        if find_tool(m):
            return m
    return None


@dataclass
class DepPlan:
    manager: str | None
    cmds: list[list[str]]                 # argv lists, run in order
    note: str = ""                        # explanation shown to the user
    manual: str = ""                      # command the user can run themselves
    env: dict = field(default_factory=dict)


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _linux_script(mgr: str, action: str, pkgs: list[str]) -> str | None:
    names = [LINUX_PKGS[mgr][p] for p in pkgs]
    j = " ".join(names)
    if mgr == "apt-get":
        pre = "export DEBIAN_FRONTEND=noninteractive; apt-get update && "
        if action == "install":
            return pre + f"apt-get install -y {j}"
        return pre + f"apt-get install -y --only-upgrade {j}"
    if mgr == "dnf":
        if action == "install":
            # Fedora ships ffmpeg as "ffmpeg-free" unless RPM Fusion is enabled
            parts = [("dnf install -y ffmpeg || dnf install -y ffmpeg-free") if n == "ffmpeg"
                     else f"dnf install -y {n}" for n in names]
            return " && ".join(f"( {p} )" for p in parts)
        return ("for p in ffmpeg ffmpeg-free mkvtoolnix; do "
                "rpm -q $p >/dev/null 2>&1 && dnf upgrade -y $p; done; true")
    if mgr == "pacman":
        if action == "install":
            return f"pacman -S --noconfirm --needed {j}"
        return None           # partial upgrades are unsupported on Arch
    if mgr == "zypper":
        verb = "install" if action == "install" else "update"
        return f"zypper --non-interactive {verb} {j}"
    return None


def dep_plan(action: str, pkgs: list[str], full: bool = True) -> DepPlan:
    """action: 'install' (pkgs = missing ones) or 'update' (pkgs = all).
    full=False skips slow checks (used only for UI preview)."""
    mgr = detect_manager()
    if not pkgs:
        return DepPlan(mgr, [], note="Nothing to install — all tools are present.")

    if IS_MAC:
        if not mgr:
            return DepPlan(None, [], note=(
                "Homebrew isn't installed. Its installer needs your password, so it has to run "
                "in Terminal. Use “Open in Terminal”, then press Recheck when it's done."),
                manual=f"{BREW_INSTALL} && eval \"$(/opt/homebrew/bin/brew shellenv 2>/dev/null || "
                       f"/usr/local/bin/brew shellenv)\" && brew install {' '.join(pkgs)}")
        brew = find_tool("brew")
        env = {"HOMEBREW_NO_ENV_HINTS": "1", "NONINTERACTIVE": "1", "HOMEBREW_NO_EMOJI": "1"}
        if action == "install":
            return DepPlan(mgr, [[brew, "install", *pkgs]], env=env,
                           manual=f"brew install {' '.join(pkgs)}")
        todo = pkgs
        if full:
            todo = [p for p in pkgs if run_cmd([brew, "list", "--versions", p]).stdout.strip()]
        if not todo:
            return DepPlan(mgr, [], note="ffmpeg / MKVToolNix weren't installed with Homebrew — "
                                         "update them the way you installed them.")
        return DepPlan(mgr, [[brew, "upgrade", *todo]], env=env,
                       manual=f"brew upgrade {' '.join(todo)}")

    if IS_WIN:
        if not mgr:
            return DepPlan(None, [], note=(
                "winget wasn't found. Install “App Installer” from the Microsoft Store "
                "(it provides winget), or download the tools manually:\n" + MANUAL_LINKS))
        winget = find_tool("winget")
        verb = "install" if action == "install" else "upgrade"
        cmds = [[winget, verb, "--id", WINGET_IDS[p], "-e", "--silent",
                 "--accept-source-agreements", "--accept-package-agreements"] for p in pkgs]
        return DepPlan(mgr, cmds, note="Windows may ask for permission (UAC) during install.",
                       manual="\n".join(f"winget {verb} --id {WINGET_IDS[p]} -e" for p in pkgs))

    # Linux / other Unix
    if not mgr:
        return DepPlan(None, [], note="No supported package manager found (apt, dnf, pacman, "
                                      "zypper). Install with your distro's tools:\n" + MANUAL_LINKS)
    script = _linux_script(mgr, action, pkgs)
    if script is None:
        return DepPlan(mgr, [], note="Arch doesn't support updating single packages. "
                                     "Run a full system update instead:", manual="sudo pacman -Syu")
    import shlex
    manual = f"sudo sh -c {shlex.quote(script)}"
    if _is_root():
        return DepPlan(mgr, [["sh", "-c", script]], manual=manual)
    pkexec = find_tool("pkexec")
    if pkexec:
        return DepPlan(mgr, [[pkexec, "sh", "-c", script]], manual=manual,
                       note="You'll be asked for your password.")
    return DepPlan(mgr, [], manual=manual, note=(
        "Administrator rights are needed and no graphical password prompt (pkexec) was "
        "found. Run this in a terminal, then press Recheck:"))


_NOISE = re.compile(r"^[\s\-\\|/█▒░▓■□]*$")


def run_stream(args, on_line, env: dict | None = None) -> int:
    """Run a command with stdout+stderr merged, streaming lines. Returns exit code."""
    full_env = os.environ.copy()
    full_env.update(env or {})
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                            errors="replace", bufsize=1, env=full_env, **_POPEN_KW)
    last = None
    for line in proc.stdout:          # universal newlines also splits on '\r' progress
        line = line.rstrip()
        if not line or _NOISE.match(line) or line == last:
            continue
        last = line
        on_line(line)
    return proc.wait()


def explain_exit(manager: str | None, rc: int) -> str:
    if rc == 0:
        return "finished"
    if manager == "winget":
        code = rc & 0xFFFFFFFF
        known = {0x8A15002B: "already up to date", 0x8A150061: "already installed",
                 0x8A150014: "package not found"}
        return known.get(code, f"exit code 0x{code:08X}")
    if rc == 126 or rc == 127:
        return "cancelled or not authorised" if rc == 126 else "command not found"
    return f"exit code {rc}"


class Cancelled(Exception):
    pass


def run_with_progress(args, on_line, cancel: threading.Event, holder: dict):
    """Run a process, feeding each stdout line to on_line. Returns (rc, out, err)."""
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                            errors="replace", bufsize=1, **_POPEN_KW)
    holder["proc"] = proc
    err_buf: list[str] = []
    t = threading.Thread(target=lambda: err_buf.append(proc.stderr.read()), daemon=True)
    t.start()
    out_lines = []
    try:
        for line in proc.stdout:
            out_lines.append(line)
            on_line(line.strip())
    finally:
        proc.wait()
        t.join(timeout=5)
        holder.pop("proc", None)
    if cancel.is_set():
        raise Cancelled()
    return proc.returncode, "".join(out_lines), "".join(err_buf)


def last_error_line(*texts: str, default="failed") -> str:
    lines = [l.strip() for t in texts for l in (t or "").splitlines() if l.strip()]
    lines = [l for l in lines if not l.startswith("#GUI#progress") and "=" not in l[:20]]
    for l in reversed(lines):
        if "error" in l.lower():
            return l.replace("#GUI#error", "Error:").strip()
    return lines[-1] if lines else default


# ═════════════════════════════════════════════════════════════════════════════
#  Data model
# ═════════════════════════════════════════════════════════════════════════════

CODEC_SHORT = {
    "SubRip/SRT": "SRT", "SubStationAlpha": "ASS", "HDMV PGS": "PGS",
    "VobSub": "VobSub", "AC-3": "AC3", "E-AC-3": "EAC3", "DTS-HD Master Audio": "DTS-HD MA",
    "TrueHD Atmos": "TrueHD Atmos", "mov_text": "TX3G", "hdmv_pgs_subtitle": "PGS",
    "dvd_subtitle": "VobSub", "subrip": "SRT",
}


def short_codec(c: str) -> str:
    c = c or "?"
    return CODEC_SHORT.get(c, c.upper() if len(c) <= 5 else c)


def channels_label(n: int) -> str:
    return {1: "mono", 2: "2.0", 6: "5.1", 7: "6.1", 8: "7.1"}.get(n, f"{n}ch") if n else ""


@dataclass
class Track:
    kind: str                 # "audio" | "subtitle"
    n: int                    # 1-based index within its kind (ffmpeg a:N-1 / s:N-1)
    tid: int                  # mkvmerge track id, or ffprobe stream index
    uid: str | None
    codec: str
    lang: str
    title: str
    default: bool
    forced: bool
    sdh: bool
    channels: int = 0

    @property
    def commentary(self) -> bool:
        return "comment" in self.title.lower()

    def chip_text(self, is_default: bool) -> str:
        bits = [lang_name(self.lang)]
        if self.kind == "audio":
            bits.append(" ".join(x for x in (short_codec(self.codec), channels_label(self.channels)) if x))
        else:
            bits.append(short_codec(self.codec))
            if self.forced:
                bits.append("Forced")
            if self.sdh:
                bits.append("SDH")
        if self.title:
            t = self.title if len(self.title) <= 22 else self.title[:21] + "…"
            bits.append(f"“{t}”")
        return f"{'★ ' if is_default else ''}{self.n}  " + " · ".join(b for b in bits if b)

    def tooltip(self) -> str:
        rows = [f"Track {self.n} ({self.kind})", f"Language: {lang_label(self.lang)}",
                f"Codec: {self.codec}"]
        if self.channels:
            rows.append(f"Channels: {self.channels}")
        if self.title:
            rows.append(f"Title: {self.title}")
        flags = [n for n, v in (("default", self.default), ("forced", self.forced),
                                ("SDH", self.sdh)) if v]
        rows.append("Flags in file: " + (", ".join(flags) if flags else "none"))
        rows.append("")
        rows.append("Click: make default   ·   Checkbox: keep / remove")
        return "\n".join(rows)


KEEP = "keep"   # sentinel: leave default flags as they currently are in the file


@dataclass
class MediaFile:
    path: Path
    rel: str
    audio: list[Track] = field(default_factory=list)
    subs: list[Track] = field(default_factory=list)
    video_count: int = 0
    stream_count: int = 0
    duration: float = 0.0
    error: str | None = None
    note: str = ""            # transient message from bulk actions
    # editable state
    audio_choice: object = KEEP     # KEEP | int index
    sub_choice: object = KEEP       # KEEP | int index | None (no default)
    audio_keep: list[bool] = field(default_factory=list)
    sub_keep: list[bool] = field(default_factory=list)

    def __post_init__(self):
        self.reset()

    @property
    def is_mkv(self) -> bool:
        return self.path.suffix.lower() == ".mkv"

    # ── state helpers ───────────────────────────────────────────────────────
    def reset(self):
        self.audio_choice = KEEP
        self.sub_choice = KEEP
        self.audio_keep = [True] * len(self.audio)
        self.sub_keep = [True] * len(self.subs)
        self.note = ""

    def tracks(self, kind):
        return self.audio if kind == "audio" else self.subs

    def keep(self, kind):
        return self.audio_keep if kind == "audio" else self.sub_keep

    def choice(self, kind):
        return self.audio_choice if kind == "audio" else self.sub_choice

    def _set_choice(self, kind, v):
        if kind == "audio":
            self.audio_choice = v
        else:
            self.sub_choice = v

    def eff_flags(self, kind) -> list[bool]:
        tr, keep, ch = self.tracks(kind), self.keep(kind), self.choice(kind)
        if ch is KEEP:
            flags = [t.default for t in tr]
        else:
            flags = [i == ch for i in range(len(tr))]
        return [f and k for f, k in zip(flags, keep)]

    def eff_default(self, kind) -> int | None:
        for i, f in enumerate(self.eff_flags(kind)):
            if f:
                return i
        return None

    def orig_flags(self, kind) -> list[bool]:
        return [t.default for t in self.tracks(kind)]

    def defaults_changed(self, kind) -> bool:
        keep = self.keep(kind)
        a = [f for f, k in zip(self.eff_flags(kind), keep) if k]
        b = [f for f, k in zip(self.orig_flags(kind), keep) if k]
        return a != b

    def has_removals(self) -> bool:
        return not all(self.audio_keep) or not all(self.sub_keep)

    def removed_count(self) -> int:
        return self.audio_keep.count(False) + self.sub_keep.count(False)

    def is_dirty(self) -> bool:
        if self.error:
            return False
        return (self.has_removals() or self.defaults_changed("audio")
                or self.defaults_changed("subtitle"))

    def _normalize(self):
        # audio: never end with a removed track as default; keep a default if one existed
        if self.audio:
            kept = [i for i, k in enumerate(self.audio_keep) if k]
            ch = self.audio_choice
            if ch is not KEEP and not self.audio_keep[ch]:
                self.audio_choice = kept[0] if kept else KEEP
            elif ch is KEEP and any(self.orig_flags("audio")) and self.eff_default("audio") is None and kept:
                self.audio_choice = kept[0]
        if self.subs:
            ch = self.sub_choice
            if isinstance(ch, int) and not self.sub_keep[ch]:
                self.sub_choice = None

    def set_default(self, kind, idx):
        """idx = track index, or None (subtitles only) for 'no default'."""
        if idx is not None:
            self.keep(kind)[idx] = True
        self._set_choice(kind, idx)
        self._normalize()
        self.note = ""

    def set_keep(self, kind, idx, value: bool) -> bool:
        keep = self.keep(kind)
        if kind == "audio" and not value and keep[idx] and sum(keep) == 1:
            return False        # refuse to remove the last audio track
        keep[idx] = value
        self._normalize()
        self.note = ""
        return True

    def summary(self) -> str:
        parts = []
        if self.defaults_changed("audio"):
            d = self.eff_default("audio")
            parts.append("🔊 → " + (lang_name(self.audio[d].lang) + f" (#{d + 1})" if d is not None else "none"))
        if self.defaults_changed("subtitle"):
            d = self.eff_default("subtitle")
            parts.append("💬 → " + (lang_name(self.subs[d].lang) + f" (#{d + 1})" if d is not None else "none"))
        if self.has_removals():
            n = self.removed_count()
            parts.append(f"✂ remove {n} track{'s' if n != 1 else ''}")
        return "   ".join(parts)


# ═════════════════════════════════════════════════════════════════════════════
#  Probing
# ═════════════════════════════════════════════════════════════════════════════

def _probe_mkv(mf: MediaFile):
    r = run_cmd([TOOLS["mkvmerge"], "-J", str(mf.path)])
    try:
        j = json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        raise RuntimeError(last_error_line(r.stdout, r.stderr, default="mkvmerge could not read file"))
    if j.get("errors"):
        raise RuntimeError(j["errors"][0])
    if not j.get("container", {}).get("recognized", True):
        raise RuntimeError("not a recognised Matroska file")
    for t in j.get("tracks", []):
        typ, p = t.get("type"), t.get("properties", {}) or {}
        if typ == "video":
            mf.video_count += 1
            continue
        if typ not in ("audio", "subtitles"):
            continue
        kind = "audio" if typ == "audio" else "subtitle"
        lst = mf.audio if kind == "audio" else mf.subs
        lst.append(Track(
            kind=kind, n=len(lst) + 1, tid=int(t["id"]),
            uid=str(p["uid"]) if p.get("uid") is not None else None,
            codec=t.get("codec", "?"),
            lang=norm_lang(p.get("language") or p.get("language_ietf")),
            title=p.get("track_name", "") or "",
            default=bool(p.get("default_track")), forced=bool(p.get("forced_track")),
            sdh=bool(p.get("flag_hearing_impaired")),
            channels=int(p.get("audio_channels", 0) or 0),
        ))
    mf.stream_count = len(j.get("tracks", []))


def _probe_ffprobe(mf: MediaFile):
    r = run_cmd([TOOLS["ffprobe"], "-v", "error", "-show_streams", "-show_format",
                 "-of", "json", str(mf.path)])
    if r.returncode != 0:
        raise RuntimeError(last_error_line(r.stderr, default="ffprobe error"))
    j = json.loads(r.stdout or "{}")
    streams = j.get("streams", [])
    mf.stream_count = len(streams)
    try:
        mf.duration = float(j.get("format", {}).get("duration") or 0)
    except ValueError:
        mf.duration = 0.0
    for s in streams:
        kind = s.get("codec_type")
        if kind == "video":
            mf.video_count += 1
            continue
        if kind not in ("audio", "subtitle"):
            continue
        tags = s.get("tags", {}) or {}
        disp = s.get("disposition", {}) or {}
        lst = mf.audio if kind == "audio" else mf.subs
        lst.append(Track(
            kind=kind, n=len(lst) + 1, tid=int(s.get("index", 0)), uid=None,
            codec=s.get("codec_name", "?"), lang=norm_lang(tags.get("language")),
            title=tags.get("title", "") or "",
            default=bool(disp.get("default")), forced=bool(disp.get("forced")),
            sdh=bool(disp.get("hearing_impaired")), channels=int(s.get("channels", 0) or 0),
        ))


def probe_file(path: Path, root: Path | None = None) -> MediaFile:
    try:
        rel = str(path.relative_to(root)) if root else path.name
    except ValueError:
        rel = path.name
    mf = MediaFile(path=path, rel=rel)
    try:
        need = "mkvmerge" if path.suffix.lower() == ".mkv" else "ffprobe"
        if not TOOLS.get(need):
            raise RuntimeError(f"{need} is not installed (see 🧰 Dependencies)")
        if path.suffix.lower() == ".mkv":
            _probe_mkv(mf)
        else:
            _probe_ffprobe(mf)
    except Exception as e:  # noqa: BLE001
        mf.audio, mf.subs = [], []
        mf.error = str(e) or e.__class__.__name__
    mf.reset()
    return mf


def _natural_key(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def list_media(root: Path, recursive: bool, exts: set[str]) -> list[Path]:
    def ok(p: Path) -> bool:
        return p.suffix.lower() in exts and not p.name.startswith(".") and TMP_TAG not in p.name
    out = []
    if recursive:
        for dp, dns, fns in os.walk(root):
            dns[:] = [d for d in dns if not d.startswith(".")]
            for fn in fns:
                p = Path(dp) / fn
                if ok(p):
                    out.append(p)
    else:
        out = [p for p in root.iterdir() if p.is_file() and ok(p)]
    return sorted(out, key=lambda p: _natural_key(str(p.relative_to(root))))


def list_videos(root: Path, recursive: bool) -> list[Path]:
    return list_media(root, recursive, VIDEO_EXTS)


# ═════════════════════════════════════════════════════════════════════════════
#  Matching & bulk operations (pure functions on MediaFile)
# ═════════════════════════════════════════════════════════════════════════════

def match_score(src: Track, dst: Track) -> int | None:
    if src.lang != dst.lang:
        return None
    s = 0
    s += 4 if src.sdh == dst.sdh else 0
    s += 4 if src.forced == dst.forced else 0
    s += 5 if src.commentary == dst.commentary else 0
    s += 3 if src.title and src.title.strip().lower() == dst.title.strip().lower() else 0
    s += 1 if short_codec(src.codec) == short_codec(dst.codec) else 0
    s += 1 if src.channels == dst.channels else 0
    return s


def best_match(src: Track, candidates: list[Track], prefer=None) -> int | None:
    best, best_s = None, -1
    for i, c in enumerate(candidates):
        s = match_score(src, c)
        if s is None:
            continue
        if prefer is not None and prefer[i]:
            s += 0.5          # tie-break toward kept tracks
        if s > best_s:
            best, best_s = i, s
    return best


def copy_choices(src: MediaFile, dst: MediaFile) -> list[str]:
    """Apply src's keep/remove + defaults onto dst by language matching. Returns notes."""
    notes = []
    for kind in ("audio", "subtitle"):
        s_tr, d_tr = src.tracks(kind), dst.tracks(kind)
        s_keep = src.keep(kind)
        new_keep = list(dst.keep(kind))
        for i, t in enumerate(d_tr):
            j = best_match(t, s_tr)
            if j is not None:
                new_keep[i] = s_keep[j]
        if kind == "audio" and d_tr and not any(new_keep):
            notes.append("would remove all audio — audio kept")
            new_keep = list(dst.keep(kind))
        dst.keep(kind)[:] = new_keep

        sd = src.eff_default(kind)
        if sd is None:
            if kind == "subtitle" and src.subs:
                dst.sub_choice = None
        else:
            j = best_match(s_tr[sd], d_tr, prefer=dst.keep(kind))
            if j is None:
                label = "audio" if kind == "audio" else "subtitle"
                notes.append(f"no {lang_name(s_tr[sd].lang)} {label}")
            else:
                dst.keep(kind)[j] = True
                dst._set_choice(kind, j)
        dst._normalize()
    dst.note = "; ".join(notes)
    return notes


def set_default_by_lang(mf: MediaFile, audio_lang: str | None, sub_lang: object,
                        sub_pref: str = "full") -> list[str]:
    """audio_lang: code or None (don't change). sub_lang: code, None (don't change) or KEEP?—
    use the string '__none__' for 'no default subtitle'."""
    notes = []
    if audio_lang and mf.audio:
        cands = [i for i, t in enumerate(mf.audio) if t.lang == audio_lang]
        if cands:
            cands.sort(key=lambda i: (not mf.audio_keep[i], mf.audio[i].commentary, -mf.audio[i].channels))
            mf.set_default("audio", cands[0])
        else:
            notes.append(f"no {lang_name(audio_lang)} audio")
    if sub_lang == "__none__":
        if mf.subs:
            mf.set_default("subtitle", None)
    elif sub_lang:
        cands = [i for i, t in enumerate(mf.subs) if t.lang == sub_lang]
        if cands:
            def score(i):
                t = mf.subs[i]
                want = {"full": (False, False), "forced": (True, False), "sdh": (False, True)}[sub_pref]
                return (not mf.sub_keep[i], (t.forced, t.sdh) != want, t.forced, t.sdh, t.commentary)
            cands.sort(key=score)
            mf.set_default("subtitle", cands[0])
        else:
            notes.append(f"no {lang_name(sub_lang)} subtitle")
    mf.note = "; ".join(notes)
    return notes


def filter_languages(mf: MediaFile, audio_langs: set[str] | None,
                     sub_langs: set[str] | None) -> list[str]:
    """Keep only tracks whose language is in the set (None = don't touch that kind)."""
    notes = []
    if audio_langs is not None and mf.audio:
        new = [t.lang in audio_langs for t in mf.audio]
        if any(new):
            mf.audio_keep[:] = new
        else:
            notes.append("no audio in kept languages — audio untouched")
    if sub_langs is not None and mf.subs:
        mf.sub_keep[:] = [t.lang in sub_langs for t in mf.subs]
    mf._normalize()
    mf.note = "; ".join(notes)
    return notes


# ═════════════════════════════════════════════════════════════════════════════
#  Applying changes
# ═════════════════════════════════════════════════════════════════════════════

def _tmp_path(p: Path) -> Path:
    return p.with_name(f".{p.stem}{TMP_TAG}{p.suffix}")


def _check_space(p: Path):
    need = p.stat().st_size * 1.02 + 50 * 1024 * 1024
    free = shutil.disk_usage(p.parent).free
    if free < need:
        raise RuntimeError(f"not enough free space (need ~{need / 1e9:.1f} GB, have {free / 1e9:.1f} GB)")


def _verify(tmp: Path, mf: MediaFile):
    new = probe_file(tmp)
    if new.error:
        raise RuntimeError(f"verification failed: {new.error}")
    want_a, want_s = sum(mf.audio_keep), sum(mf.sub_keep)
    if (len(new.audio), len(new.subs), new.video_count) != (want_a, want_s, mf.video_count):
        raise RuntimeError(
            f"verification failed: expected {mf.video_count}v/{want_a}a/{want_s}s, "
            f"got {new.video_count}v/{len(new.audio)}a/{len(new.subs)}s")


def _swap_in(tmp: Path, dst: Path):
    try:
        shutil.copymode(dst, tmp)
    except OSError:
        pass
    os.replace(tmp, dst)


def _apply_mkvpropedit(mf: MediaFile):
    args = [TOOLS["mkvpropedit"], str(mf.path)]
    for kind in ("audio", "subtitle"):
        if not mf.defaults_changed(kind):
            continue
        for t, flag in zip(mf.tracks(kind), mf.eff_flags(kind)):
            sel = f"track:={t.uid}" if t.uid else f"track:{t.tid + 1}"
            args += ["--edit", sel, "--set", f"flag-default={int(flag)}"]
    r = run_cmd(args)
    if r.returncode not in (0, 1):
        raise RuntimeError(last_error_line(r.stdout, r.stderr, default="mkvpropedit failed"))


def _apply_mkvmerge(mf, progress, cancel, holder):
    tmp = _tmp_path(mf.path)
    args = [TOOLS["mkvmerge"], "--gui-mode", "-o", str(tmp)]
    for kind, sel, none in (("audio", "--audio-tracks", "--no-audio"),
                            ("subtitle", "--subtitle-tracks", "--no-subtitles")):
        tr, keep = mf.tracks(kind), mf.keep(kind)
        kept = [t.tid for t, k in zip(tr, keep) if k]
        if not tr:
            continue
        if not kept:
            args.append(none)
        elif len(kept) < len(tr):
            args += [sel, ",".join(map(str, kept))]
        for t, k, f in zip(tr, keep, mf.eff_flags(kind)):
            if k:
                args += ["--default-track-flag", f"{t.tid}:{int(f)}"]
    args.append(str(mf.path))

    def on_line(line):
        m = re.match(r"#GUI#progress (\d+)%", line)
        if m:
            progress(int(m.group(1)))
    try:
        rc, out, err = run_with_progress(args, on_line, cancel, holder)
        if rc not in (0, 1):
            raise RuntimeError(last_error_line(out, err, default="mkvmerge failed"))
        _verify(tmp, mf)
        _swap_in(tmp, mf.path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _apply_ffmpeg(mf, progress, cancel, holder):
    tmp = _tmp_path(mf.path)
    args = [TOOLS["ffmpeg"], "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-progress", "pipe:1", "-nostats", "-i", str(mf.path), "-map", "0"]
    for kind, spec in (("audio", "a"), ("subtitle", "s")):
        for i, k in enumerate(mf.keep(kind)):
            if not k:
                args += ["-map", f"-0:{spec}:{i}"]
    args += ["-c", "copy", "-map_metadata", "0", "-map_chapters", "0"]
    for kind, spec in (("audio", "a"), ("subtitle", "s")):
        out_i = 0
        for k, f in zip(mf.keep(kind), mf.eff_flags(kind)):
            if k:
                args += [f"-disposition:{spec}:{out_i}", "+default" if f else "-default"]
                out_i += 1
    args.append(str(tmp))

    dur = mf.duration

    def on_line(line):
        if dur and line.startswith("out_time_us="):
            try:
                progress(min(100, int(int(line.split("=", 1)[1]) / 1e6 / dur * 100)))
            except ValueError:
                pass
    try:
        rc, out, err = run_with_progress(args, on_line, cancel, holder)
        if rc != 0:
            raise RuntimeError(last_error_line(err, default="ffmpeg failed"))
        _verify(tmp, mf)
        _swap_in(tmp, mf.path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def apply_file(mf: MediaFile, progress=lambda p: None, cancel: threading.Event | None = None,
               holder: dict | None = None) -> str:
    """Write mf's pending changes to disk. Returns a short description; raises on failure."""
    cancel = cancel or threading.Event()
    holder = holder if holder is not None else {}
    if not mf.path.exists():
        raise RuntimeError("file no longer exists")
    if mf.is_mkv and not mf.has_removals():
        _apply_mkvpropedit(mf)
        progress(100)
        return "defaults updated (in place)"
    _check_space(mf.path)
    if mf.is_mkv:
        _apply_mkvmerge(mf, progress, cancel, holder)
    else:
        _apply_ffmpeg(mf, progress, cancel, holder)
    return "rewritten" + (f", {mf.removed_count()} track(s) removed" if mf.has_removals() else "")


# ═════════════════════════════════════════════════════════════════════════════
#  Music tags (mutagen — edits tags in place, never touches the audio data)
# ═════════════════════════════════════════════════════════════════════════════

try:
    import mutagen
    from mutagen.asf import ASFTags
    from mutagen.flac import FLAC, Picture
    from mutagen.id3 import APIC, COMM, ID3, Frames as ID3Frames
    from mutagen.mp4 import MP4Cover, MP4Tags
    HAVE_MUTAGEN = True
except ImportError:          # running from source without `pip install mutagen`
    HAVE_MUTAGEN = False

AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".m4b", ".ogg", ".oga", ".opus",
              ".wav", ".aif", ".aiff", ".aifc", ".wma"}

# (key, label) — the fields shown in the table and the edit panel
TAG_FIELDS = [
    ("title", "Title"), ("artist", "Artist"), ("album", "Album"),
    ("albumartist", "Album artist"), ("year", "Year"), ("track", "Track"),
    ("disc", "Disc"), ("genre", "Genre"), ("composer", "Composer"),
    ("comment", "Comment"),
]
TAG_KEYS = [k for k, _ in TAG_FIELDS]
MULTI_SEP = "; "            # how multi-value tags (e.g. two artists) are shown and split
NUM_RE = re.compile(r"^\s*(\d*)\s*(?:/\s*(\d*)\s*)?$")   # "3", "3/12", "/12", ""

ID3_MAP = {"title": "TIT2", "artist": "TPE1", "album": "TALB", "albumartist": "TPE2",
           "year": "TDRC", "track": "TRCK", "disc": "TPOS", "genre": "TCON", "composer": "TCOM"}
VC_MAP = {"title": "TITLE", "artist": "ARTIST", "album": "ALBUM", "albumartist": "ALBUMARTIST",
          "year": "DATE", "genre": "GENRE", "composer": "COMPOSER", "comment": "COMMENT"}
MP4_MAP = {"title": "\xa9nam", "artist": "\xa9ART", "album": "\xa9alb", "albumartist": "aART",
           "year": "\xa9day", "genre": "\xa9gen", "composer": "\xa9wrt", "comment": "\xa9cmt"}
ASF_MAP = {"title": "Title", "artist": "Author", "album": "WM/AlbumTitle",
           "albumartist": "WM/AlbumArtist", "year": "WM/Year", "track": "WM/TrackNumber",
           "disc": "WM/PartOfSet", "genre": "WM/Genre", "composer": "WM/Composer",
           "comment": "Description"}
SINGLE_VALUE = {"year", "track", "disc", "comment"}      # never split on MULTI_SEP


def split_num(s: str) -> tuple[str, str]:
    """'3/12' → ('3', '12'). Raises ValueError for anything that isn't a number pair."""
    m = NUM_RE.match(s or "")
    if not m:
        raise ValueError(f"“{s}” isn't a number (use 3 or 3/12)")
    return m.group(1) or "", m.group(2) or ""


def join_num(n: str, total: str) -> str:
    return f"{n}/{total}" if total else n


def _split_multi(key: str, value: str) -> list[str]:
    if key in SINGLE_VALUE:
        return [value]
    parts = [p.strip() for p in value.split(";")]
    return [p for p in parts if p] or [value]


def image_mime(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return None


@dataclass
class AudioFile:
    path: Path
    rel: str
    family: str = ""                    # id3 | vorbis | mp4 | asf
    fmt: str = ""                       # MP3, FLAC, …
    duration: float = 0.0
    bitrate: int = 0
    sample_rate: int = 0
    orig: dict = field(default_factory=dict)
    tags: dict = field(default_factory=dict)        # pending values
    pictures: list = field(default_factory=list)    # [(data, mime)] as read; [0] = front cover
    art_set: bool = False                           # cover art has a pending change
    art_new: tuple | None = None                    # (data, mime) or None = remove
    error: str = ""
    status: str = ""                                # "" | ok | fail (last save)
    status_msg: str = ""

    @property
    def art_supported(self) -> bool:
        return self.family in ("id3", "vorbis", "mp4")

    def cover(self) -> tuple | None:
        if self.art_set:
            return self.art_new
        return self.pictures[0] if self.pictures else None

    def set_cover(self, art: tuple | None):
        orig = self.pictures[0] if self.pictures else None
        if art is None and not self.pictures:
            self.art_set, self.art_new = False, None
        elif art is not None and len(self.pictures) == 1 and orig and orig[0] == art[0]:
            self.art_set, self.art_new = False, None          # same image as on disk
        else:
            self.art_set, self.art_new = True, art

    def changed_keys(self) -> list[str]:
        return [k for k in TAG_KEYS if self.tags.get(k, "") != self.orig.get(k, "")]

    def is_dirty(self) -> bool:
        return not self.error and (self.art_set or bool(self.changed_keys()))

    def reset(self):
        self.tags = dict(self.orig)
        self.art_set, self.art_new = False, None

    def summary(self) -> str:
        bits = [dict(TAG_FIELDS)[k].lower() for k in self.changed_keys()]
        if self.art_set:
            bits.append("cover removed" if self.art_new is None else "new cover")
        return ", ".join(bits)


def list_audio(root: Path, recursive: bool) -> list[Path]:
    return list_media(root, recursive, AUDIO_EXTS)


# ── per-format readers ────────────────────────────────────────────────────

def _read_id3(tags, af: AudioFile):
    for key, fid in ID3_MAP.items():
        fr = tags.get(fid)
        if fr is None:
            continue
        vals = fr.genres if fid == "TCON" else [str(t) for t in fr.text]
        af.orig[key] = MULTI_SEP.join(v for v in vals if v)
    comms = tags.getall("COMM")
    pick = ([c for c in comms if not c.desc]
            or [c for c in comms if not c.desc.lower().startswith(("itun", "id3v1"))])
    if pick:
        af.orig["comment"] = "\n".join(str(t) for t in pick[0].text)
    pics = tags.getall("APIC")
    pics.sort(key=lambda p: p.type != 3)        # front cover first
    af.pictures = [(p.data, p.mime or image_mime(p.data) or "image/jpeg") for p in pics]


def _vc_first(tags, *keys) -> list:
    for k in keys:
        v = tags.get(k)
        if v:
            return v
    return []


def _read_vorbis(f, tags, af: AudioFile):
    for key, vk in VC_MAP.items():
        alt = {"albumartist": ("ALBUM ARTIST",), "comment": ("DESCRIPTION",)}.get(key, ())
        vals = _vc_first(tags, vk, *alt)
        if vals:
            af.orig[key] = ("\n" if key == "comment" else MULTI_SEP).join(vals)
    for key, nk, tks in (("track", "TRACKNUMBER", ("TRACKTOTAL", "TOTALTRACKS")),
                         ("disc", "DISCNUMBER", ("DISCTOTAL", "TOTALDISCS"))):
        n = (_vc_first(tags, nk) or [""])[0]
        total = ""
        if "/" in n:
            n, total = (x.strip() for x in n.split("/", 1))
        total = total or (_vc_first(tags, *tks) or [""])[0]
        if n or total:
            af.orig[key] = join_num(n, total)
    pics = []
    if isinstance(f, FLAC):
        pics = list(f.pictures)
    else:
        for b64 in tags.get("METADATA_BLOCK_PICTURE", []):
            try:
                pics.append(Picture(base64.b64decode(b64)))
            except Exception:  # noqa: BLE001 — skip a corrupt picture block
                pass
    pics.sort(key=lambda p: p.type != 3)
    af.pictures = [(p.data, p.mime or image_mime(p.data) or "image/jpeg") for p in pics]


def _read_mp4(tags, af: AudioFile):
    for key, atom in MP4_MAP.items():
        vals = tags.get(atom)
        if vals:
            af.orig[key] = ("\n" if key == "comment" else MULTI_SEP).join(str(v) for v in vals)
    for key, atom in (("track", "trkn"), ("disc", "disk")):
        v = tags.get(atom)
        if v:
            n, total = (list(v[0]) + [0, 0])[:2]
            af.orig[key] = join_num(str(n) if n else "", str(total) if total else "")
    af.pictures = [(bytes(c), "image/png" if c.imageformat == MP4Cover.FORMAT_PNG else "image/jpeg")
                   for c in tags.get("covr", [])]


def _read_asf(tags, af: AudioFile):
    for key, ak in ASF_MAP.items():
        vals = [str(v) for v in tags.get(ak, [])]
        if any(vals):
            af.orig[key] = MULTI_SEP.join(v for v in vals if v)


def _family(tags) -> str:
    if isinstance(tags, ID3):
        return "id3"
    if isinstance(tags, MP4Tags):
        return "mp4"
    if isinstance(tags, ASFTags):
        return "asf"
    return "vorbis"


def _family_of(f) -> str:
    """Family for a file that may have no tags yet."""
    name = type(f).__name__
    if name in ("MP3", "EasyMP3", "WAVE", "AIFF", "TrueAudio"):
        return "id3"
    if name in ("MP4", "EasyMP4"):
        return "mp4"
    if name == "ASF":
        return "asf"
    return "vorbis"


def _open_audio(path: Path):
    f = mutagen.File(str(path))
    if f is None:
        raise RuntimeError("not a recognised audio file")
    return f


def read_audio(path: Path, root: Path | None = None) -> AudioFile:
    rel = str(path.relative_to(root)) if root else path.name
    af = AudioFile(path=path, rel=rel)
    if not HAVE_MUTAGEN:
        af.error = "mutagen is not installed"
        return af
    try:
        f = _open_audio(path)
        info = f.info
        af.duration = float(getattr(info, "length", 0) or 0)
        af.bitrate = int(getattr(info, "bitrate", 0) or 0)
        af.sample_rate = int(getattr(info, "sample_rate", 0) or 0)
        af.fmt = {"MP4": "M4A", "OggVorbis": "Ogg Vorbis", "OggOpus": "Opus", "OggFLAC": "Ogg FLAC",
                  "WAVE": "WAV", "ASF": "WMA"}.get(type(f).__name__, type(f).__name__)
        if af.fmt == "M4A" and "alac" in str(getattr(info, "codec", "")).lower():
            af.fmt = "M4A (ALAC)"
        tags = f.tags
        af.family = _family(tags) if tags is not None else _family_of(f)
        if tags is not None:
            {"id3": lambda: _read_id3(tags, af), "mp4": lambda: _read_mp4(tags, af),
             "asf": lambda: _read_asf(tags, af), "vorbis": lambda: _read_vorbis(f, tags, af)}[af.family]()
    except Exception as e:  # noqa: BLE001
        af.error = str(e) or type(e).__name__
    af.reset()
    return af


# ── writer ────────────────────────────────────────────────────────────────

def _write_id3(tags, af, keys):
    for key in keys:
        val = af.tags.get(key, "")
        if key == "comment":
            for k in [k for k in tags.keys() if k.startswith("COMM:") and not tags[k].desc]:
                del tags[k]
            if val:
                tags.add(COMM(encoding=3, lang="eng", desc="", text=[val]))
            continue
        fid = ID3_MAP[key]
        tags.delall(fid)
        if key in ("track", "disc"):
            val = join_num(*split_num(val))
        if val:
            tags.add(ID3Frames[fid](encoding=3, text=_split_multi(key, val)))
    if af.art_set:
        tags.delall("APIC")
        if af.art_new:
            data, mime = af.art_new
            tags.add(APIC(encoding=3, mime=mime, type=3, desc="", data=data))


def _write_vorbis(f, tags, af, keys):
    def put(k, vals):
        if k in tags:
            del tags[k]
        if vals:
            tags[k] = vals
    for key in keys:
        val = af.tags.get(key, "")
        if key in ("track", "disc"):
            n, total = split_num(val)
            nk, tk, alt = (("TRACKNUMBER", "TRACKTOTAL", "TOTALTRACKS") if key == "track"
                           else ("DISCNUMBER", "DISCTOTAL", "TOTALDISCS"))
            put(nk, [n] if n else [])
            put(alt, [])
            put(tk, [total] if total else [])
            continue
        if key == "albumartist":
            put("ALBUM ARTIST", [])
        if key == "comment":
            put("DESCRIPTION", [])
        put(VC_MAP[key], _split_multi(key, val) if val else [])
    if af.art_set:
        pic = None
        if af.art_new:
            data, mime = af.art_new
            pic = Picture()
            pic.type, pic.mime, pic.desc, pic.data = 3, mime, "", data
        if isinstance(f, FLAC):
            f.clear_pictures()
            if pic:
                f.add_picture(pic)
        else:
            for k in ("METADATA_BLOCK_PICTURE", "COVERART", "COVERARTMIME"):
                put(k, [])
            if pic:
                tags["METADATA_BLOCK_PICTURE"] = [base64.b64encode(pic.write()).decode("ascii")]


def _write_mp4(tags, af, keys):
    for key in keys:
        val = af.tags.get(key, "")
        if key in ("track", "disc"):
            atom = "trkn" if key == "track" else "disk"
            n, total = split_num(val)
            tags.pop(atom, None)
            if n or total:
                tags[atom] = [(int(n or 0), int(total or 0))]
            continue
        atom = MP4_MAP[key]
        tags.pop(atom, None)
        if key == "genre":
            tags.pop("gnre", None)
        if val:
            tags[atom] = _split_multi(key, val)
    if af.art_set:
        tags.pop("covr", None)
        if af.art_new:
            data, mime = af.art_new
            fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
            tags["covr"] = [MP4Cover(data, imageformat=fmt)]


def _write_asf(tags, af, keys):
    for key in keys:
        val = af.tags.get(key, "")
        ak = ASF_MAP[key]
        if ak in tags:
            del tags[ak]
        if key in ("track", "disc"):
            n, total = split_num(val)
            val = n if key == "track" else join_num(n, total)   # WMA has no track-total field
        if val:
            tags[ak] = _split_multi(key, val)


def write_audio(af: AudioFile) -> str:
    """Write af's pending tag changes in place. Returns a short description; raises on failure."""
    if not af.path.exists():
        raise RuntimeError("file no longer exists")
    keys = af.changed_keys()
    for k in ("track", "disc"):
        if k in keys:
            split_num(af.tags.get(k, ""))           # validate before touching the file
    f = _open_audio(af.path)
    if f.tags is None:
        f.add_tags()
    tags = f.tags
    fam = _family(tags)
    if fam == "id3":
        _write_id3(tags, af, keys)
        f.save(v2_version=3 if tags.version[:2] == (2, 3) else 4)
    else:
        {"vorbis": lambda: _write_vorbis(f, tags, af, keys),
         "mp4": lambda: _write_mp4(tags, af, keys),
         "asf": lambda: _write_asf(tags, af, keys)}[fam]()
        f.save()
    return af.summary() or "no changes"


# ═════════════════════════════════════════════════════════════════════════════
#  Self-update from GitHub Releases
# ═════════════════════════════════════════════════════════════════════════════

RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases/latest"
IS_FROZEN = bool(getattr(sys, "frozen", False))
MAC_BUNDLE = "Default Track Setter.app"
EXE_NAME = APP_ID + (".exe" if IS_WIN else "")


def parse_version(v: str) -> tuple[int, ...]:
    """'v1.2.3' → (1, 2, 3, 0). Anything after '-' or '+' is ignored."""
    core = re.split(r"[-+]", (v or "").strip().lstrip("vV"), maxsplit=1)[0]
    nums = [int(n) for n in re.findall(r"\d+", core)][:4]
    return tuple(nums + [0] * (4 - len(nums)))


def is_newer(remote: str, local: str = VERSION) -> bool:
    return parse_version(remote) > parse_version(local)


def platform_asset_suffix() -> str | None:
    """Name ending of the release asset built for this OS / CPU (see .github/workflows/build.yml)."""
    arch = platform.machine().lower()
    if IS_WIN and arch in ("amd64", "x86_64"):
        return "windows-x64.zip"
    if IS_MAC and arch == "arm64":
        return "macos-arm64.zip"
    if sys.platform.startswith("linux") and arch in ("x86_64", "amd64"):
        return "linux-x64.tar.gz"
    return None


def _ssl_context():
    try:
        import certifi              # frozen builds may not find the system's CA store
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _http_get(url: str, timeout: float = 20, accept: str = "*/*"):
    req = urllib.request.Request(url, headers={"User-Agent": f"{APP_ID}-updater/{VERSION}",
                                               "Accept": accept})
    return urllib.request.urlopen(req, timeout=timeout, context=_ssl_context())


@dataclass
class ReleaseInfo:
    version: str
    name: str
    notes: str
    page_url: str
    asset_name: str = ""
    asset_url: str = ""
    asset_size: int = 0
    asset_digest: str = ""          # "sha256:…" when GitHub provides it


def fetch_latest_release() -> ReleaseInfo:
    try:
        with _http_get(RELEASES_API, accept="application/vnd.github+json") as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise RuntimeError("no releases have been published yet") from None
        if e.code == 403:
            raise RuntimeError("GitHub rate limit reached — try again later") from None
        raise RuntimeError(f"GitHub returned HTTP {e.code}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"couldn't reach GitHub ({e.reason})") from None
    tag = data.get("tag_name") or ""
    rel = ReleaseInfo(version=tag.lstrip("vV"), name=data.get("name") or tag,
                      notes=data.get("body") or "", page_url=data.get("html_url") or RELEASES_PAGE)
    suffix = platform_asset_suffix()
    for a in data.get("assets", []):
        if suffix and a.get("name", "").endswith(suffix):
            rel.asset_name, rel.asset_url = a["name"], a["browser_download_url"]
            rel.asset_size, rel.asset_digest = int(a.get("size") or 0), a.get("digest") or ""
            break
    return rel


def update_install_target() -> tuple[Path | None, str]:
    """Where the running app lives, if it can replace itself. Returns (path, reason-if-not)."""
    if not IS_FROZEN:
        return None, "You're running from source. Update with git pull instead."
    exe = Path(sys.executable).resolve()
    if IS_MAC:
        target = exe.parents[2]
        if target.suffix != ".app":
            return None, "The app isn't inside a .app bundle, so it can't update itself."
        write_dir = target.parent
    else:
        target = write_dir = exe.parent
        if not (target / "_internal").is_dir():
            return None, "This install has an unexpected layout, so it can't update itself."
    try:
        with tempfile.TemporaryFile(dir=write_dir):
            pass
    except OSError:
        return None, f"No permission to write to {write_dir}."
    return target, ""


def download_update(rel: ReleaseInfo, stage: Path, progress=lambda done, total: None,
                    cancel: threading.Event | None = None) -> Path:
    cancel = cancel or threading.Event()
    dest = stage / rel.asset_name
    h = hashlib.sha256()
    try:
        with _http_get(rel.asset_url, timeout=60) as r, open(dest, "wb") as f:
            total = int(r.headers.get("Content-Length") or rel.asset_size or 0)
            done = 0
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                if cancel.is_set():
                    raise Cancelled()
                f.write(chunk)
                h.update(chunk)
                done += len(chunk)
                progress(done, total)
    except urllib.error.URLError as e:
        raise RuntimeError(f"download failed ({getattr(e, 'reason', e)})") from None
    if rel.asset_size and dest.stat().st_size != rel.asset_size:
        raise RuntimeError("download is incomplete")
    if rel.asset_digest.startswith("sha256:") and h.hexdigest() != rel.asset_digest[7:].lower():
        raise RuntimeError("downloaded file failed its checksum")
    return dest


def extract_update(archive: Path, stage: Path) -> Path:
    """Unpack the downloaded archive and return the new app (the .app bundle or the app folder)."""
    out = stage / "new"
    out.mkdir()
    if IS_MAC:          # ditto keeps the bundle's symlinks, permissions and signatures intact
        r = run_cmd(["ditto", "-x", "-k", str(archive), str(out)])
        if r.returncode != 0:
            raise RuntimeError(last_error_line(r.stderr, default="couldn't unpack the update"))
        new, exe = out / MAC_BUNDLE, out / MAC_BUNDLE / "Contents" / "MacOS" / APP_ID
    elif archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            z.extractall(out)
        new = out / APP_ID
        exe = new / EXE_NAME
    else:
        with tarfile.open(archive) as t:
            if hasattr(tarfile, "data_filter"):
                t.extractall(out, filter="data")
            else:
                for m in t.getmembers():
                    if m.name.startswith(("/", "..")) or "/../" in m.name:
                        raise RuntimeError("update archive contains unsafe paths")
                t.extractall(out)
        new = out / APP_ID
        exe = new / EXE_NAME
    if not exe.is_file():
        raise RuntimeError("the update archive doesn't contain the app")
    return new


_UNIX_INSTALLER = """#!/bin/sh
# Wait for the app to quit, swap in the new version, relaunch it, clean up.
PID="$1"; NEW="$2"; DST="$3"; STAGE="$4"; EXE="$5"
while kill -0 "$PID" 2>/dev/null; do sleep 0.5; done
case "$DST" in
  *.app)
    rm -rf "$DST.new"
    if ditto "$NEW" "$DST.new" && mv "$DST" "$DST.old"; then
      mv "$DST.new" "$DST" || mv "$DST.old" "$DST"
    fi
    [ -d "$DST" ] && rm -rf "$DST.old"
    rm -rf "$DST.new"
    xattr -dr com.apple.quarantine "$DST" 2>/dev/null
    open "$DST" ;;
  *)
    cp -a "$NEW/." "$DST/"
    nohup "$DST/$EXE" >/dev/null 2>&1 & ;;
esac
rm -rf "$STAGE"
"""

_WIN_INSTALLER = r"""@echo off
rem Wait for the app to quit, copy the new version over it, relaunch it, clean up.
:wait
tasklist /FI "PID eq %~1" /NH 2>nul | find " %~1 " >nul && (ping -n 2 127.0.0.1 >nul & goto wait)
robocopy "%~2" "%~3" /E /R:20 /W:1 /NFL /NDL /NJH /NJS /NP >nul
start "" "%~3\%~5"
rmdir /s /q "%~4"
"""


def launch_installer(new: Path, target: Path, stage: Path):
    """Start a detached helper that replaces `target` with `new` once this process has exited."""
    env = dict(os.environ)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"      # relaunched app starts fresh
    orig = env.pop("LD_LIBRARY_PATH_ORIG", None)      # undo PyInstaller's Linux library path
    if orig:
        env["LD_LIBRARY_PATH"] = orig
    else:
        env.pop("LD_LIBRARY_PATH", None)
    args = [str(os.getpid()), str(new), str(target), str(stage), EXE_NAME]
    if IS_WIN:
        script = stage / "install-update.bat"
        script.write_text(_WIN_INSTALLER.replace("\n", "\r\n"), encoding="ascii")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(["cmd", "/d", "/c", "call", str(script)] + args, env=env,
                         creationflags=flags, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        script = stage / "install-update.sh"
        script.write_text(_UNIX_INSTALLER, encoding="utf-8")
        subprocess.Popen(["/bin/sh", str(script)] + args, env=env, start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ═════════════════════════════════════════════════════════════════════════════
#  GUI
# ═════════════════════════════════════════════════════════════════════════════

def run_gui(start_folder: str | None = None) -> int:
    from PySide6 import QtCore, QtGui, QtWidgets
    from PySide6.QtCore import Qt, QThread, Signal

    ORANGE = "#E8A33D"
    ORANGE_TXT = "#B86E00"
    GREEN = "#3FA34D"
    RED = "#D9534F"

    def stylesheet(pt: float) -> str:
        return f"""
        QWidget {{ font-size: {pt:.1f}pt; }}
        QFrame#row {{ border: 1px solid palette(mid); border-radius: 8px; background: palette(base); }}
        QFrame#row[dirty="true"] {{ border: 2px solid {ORANGE}; }}
        QFrame#row[status="ok"] {{ border: 2px solid {GREEN}; }}
        QFrame#row[status="fail"] {{ border: 2px solid {RED}; }}
        QFrame#row[sel="true"] {{ background: palette(alternate-base); }}
        QLabel#fname {{ font-weight: bold; }}
        QLabel#kindlbl {{ font-weight: bold; }}
        QFrame#chip {{ border: 1px solid palette(mid); border-radius: 13px; background: palette(button); }}
        QFrame#chip[isdef="true"] {{ background: palette(highlight); border: 1px solid palette(highlight); }}
        QFrame#chip[isdef="true"] QPushButton {{ color: palette(highlighted-text); font-weight: bold; }}
        QFrame#chip[changed="true"] {{ border: 2px solid {ORANGE}; }}
        QFrame#chip[removed="true"] {{ border: 1px dashed palette(mid); background: transparent; }}
        QFrame#chip[removed="true"] QPushButton {{ color: palette(mid); text-decoration: line-through; }}
        QFrame#chip QPushButton {{ border: none; background: transparent; padding: 3px 2px;
                                   text-align: left; color: palette(button-text); }}
        QFrame#chip QPushButton:focus {{ border-bottom: 2px solid palette(text); }}
        QPushButton#apply {{ padding: 6px 18px; font-weight: bold; }}
        QPushButton#apply:enabled {{ background: {ORANGE}; color: black; border-radius: 5px; }}
        QGroupBox {{ font-weight: bold; margin-top: 1.2em; }}
        QGroupBox::title {{ subcontrol-origin: margin; left: 6px; padding: 0 3px; }}
        QGroupBox QLabel, QGroupBox QPushButton, QGroupBox QComboBox, QGroupBox QListWidget,
        QGroupBox QLineEdit, QGroupBox QPlainTextEdit, QGroupBox QToolButton {{ font-weight: normal; }}
        QLabel#panelhead {{ font-weight: bold; }}
        QLineEdit#tagedit[changed="true"], QPlainTextEdit#tagedit[changed="true"] {{
            border: 2px solid {ORANGE}; border-radius: 3px; }}
        QLabel#cover {{ border: 1px dashed palette(mid); border-radius: 6px; color: palette(mid); }}
        QLabel#cover[changed="true"] {{ border: 2px solid {ORANGE}; }}
        """

    def repolish(w):
        w.style().unpolish(w)
        w.style().polish(w)

    # ── flow layout (wraps chips onto multiple lines) ──────────────────────
    class FlowLayout(QtWidgets.QLayout):
        def __init__(self, parent=None, h=6, v=6):
            super().__init__(parent)
            self._items, self._h, self._v = [], h, v
            self.setContentsMargins(0, 0, 0, 0)

        def addItem(self, item): self._items.append(item)
        def count(self): return len(self._items)
        def itemAt(self, i): return self._items[i] if 0 <= i < len(self._items) else None
        def takeAt(self, i): return self._items.pop(i) if 0 <= i < len(self._items) else None
        def expandingDirections(self): return Qt.Orientation(0)
        def hasHeightForWidth(self): return True
        def heightForWidth(self, w): return self._do(QtCore.QRect(0, 0, w, 0), True)
        def sizeHint(self): return self.minimumSize()

        def setGeometry(self, r):
            super().setGeometry(r)
            self._do(r, False)

        def minimumSize(self):
            s = QtCore.QSize()
            for it in self._items:
                s = s.expandedTo(it.minimumSize())
            return s

        def _do(self, rect, test):
            x, y, lh = rect.x(), rect.y(), 0
            for it in self._items:
                sz = it.sizeHint()
                if x + sz.width() > rect.right() + 1 and lh > 0:
                    x, y, lh = rect.x(), y + lh + self._v, 0
                if not test:
                    it.setGeometry(QtCore.QRect(QtCore.QPoint(x, y), sz))
                x += sz.width() + self._h
                lh = max(lh, sz.height())
            return y + lh - rect.y()

    # ── chip ───────────────────────────────────────────────────────────────
    class Chip(QtWidgets.QFrame):
        clicked = Signal()
        keepToggled = Signal(bool)

        def __init__(self, with_checkbox=True):
            super().__init__()
            self.setObjectName("chip")
            lay = QtWidgets.QHBoxLayout(self)
            lay.setContentsMargins(8 if with_checkbox else 10, 1, 10, 1)
            lay.setSpacing(3)
            self.cb = None
            if with_checkbox:
                self.cb = QtWidgets.QCheckBox()
                self.cb.setToolTip("Keep this track (untick to remove it from the file)")
                self.cb.toggled.connect(self.keepToggled)
                lay.addWidget(self.cb)
            self.btn = QtWidgets.QPushButton()
            self.btn.setCursor(Qt.PointingHandCursor)
            self.btn.clicked.connect(self.clicked)
            lay.addWidget(self.btn)

        def set_state(self, text, is_def, kept=True, changed=False, tip=""):
            self.btn.setText(text)
            self.btn.setToolTip(tip)
            self.setToolTip(tip)
            self.btn.setAccessibleName(text + ("" if kept else " (will be removed)"))
            if self.cb:
                self.cb.blockSignals(True)
                self.cb.setChecked(kept)
                self.cb.blockSignals(False)
            for k, v in (("isdef", is_def and kept), ("removed", not kept), ("changed", changed)):
                self.setProperty(k, "true" if v else "false")
            repolish(self)
            repolish(self.btn)

    # ── one file row ───────────────────────────────────────────────────────
    class FileRow(QtWidgets.QFrame):
        changed = Signal()
        templateRequested = Signal(object)
        message = Signal(str)

        def __init__(self, mf: MediaFile):
            super().__init__()
            self.setObjectName("row")
            self.mf = mf
            self.status = ""
            self.status_msg = ""
            outer = QtWidgets.QHBoxLayout(self)
            outer.setContentsMargins(10, 8, 10, 8)
            outer.setSpacing(10)

            self.sel = QtWidgets.QCheckBox()
            self.sel.setToolTip("Select this file for bulk actions")
            self.sel.toggled.connect(self._sel_changed)
            outer.addWidget(self.sel, 0, Qt.AlignTop)

            info = QtWidgets.QVBoxLayout()
            info.setSpacing(2)
            self.name = QtWidgets.QLabel()
            self.name.setObjectName("fname")
            self.name.setWordWrap(True)
            self.name.setTextInteractionFlags(Qt.TextSelectableByMouse)
            self.summary = QtWidgets.QLabel()
            self.summary.setWordWrap(True)
            info.addWidget(self.name)
            info.addWidget(self.summary)
            info.addStretch(1)
            info_w = QtWidgets.QWidget()
            info_w.setLayout(info)
            info_w.setFixedWidth(270)
            outer.addWidget(info_w, 0)

            self.tracks_box = QtWidgets.QWidget()
            self.grid = QtWidgets.QGridLayout(self.tracks_box)
            self.grid.setContentsMargins(0, 0, 0, 0)
            self.grid.setHorizontalSpacing(8)
            self.grid.setVerticalSpacing(6)
            self.grid.setColumnStretch(1, 1)
            outer.addWidget(self.tracks_box, 1)

            btns = QtWidgets.QVBoxLayout()
            btns.setSpacing(4)
            self.tmpl_btn = QtWidgets.QToolButton()
            self.tmpl_btn.setText("⇉ To all")
            self.tmpl_btn.setToolTip("Copy this file's choices (defaults + kept/removed languages)\n"
                                     "to the selected files — or all files if none are selected.\n"
                                     "Tracks are matched by language, SDH/forced and commentary.")
            self.tmpl_btn.clicked.connect(lambda: self.templateRequested.emit(self))
            self.reset_btn = QtWidgets.QToolButton()
            self.reset_btn.setText("↺ Reset")
            self.reset_btn.setToolTip("Discard pending changes for this file")
            self.reset_btn.clicked.connect(self._reset)
            for b in (self.tmpl_btn, self.reset_btn):
                b.setToolButtonStyle(Qt.ToolButtonTextOnly)
                b.setSizePolicy(QtWidgets.QSizePolicy.Preferred, QtWidgets.QSizePolicy.Fixed)
                btns.addWidget(b)
            btns.addStretch(1)
            outer.addLayout(btns)

            self.audio_chips: list[Chip] = []
            self.sub_chips: list[Chip] = []
            self.none_chip: Chip | None = None
            self.build()

        # build / rebuild chips for current mf
        def build(self):
            while self.grid.count():
                it = self.grid.takeAt(0)
                if it.widget():
                    it.widget().deleteLater()
            self.audio_chips, self.sub_chips, self.none_chip = [], [], None
            mf = self.mf
            self.name.setText(mf.rel)
            self.name.setToolTip(str(mf.path))
            if mf.error:
                lbl = QtWidgets.QLabel(f"⚠ Could not read file: {mf.error}")
                lbl.setWordWrap(True)
                lbl.setStyleSheet(f"color: {RED};")
                self.grid.addWidget(lbl, 0, 0, 1, 2)
                self.tmpl_btn.setEnabled(False)
                self.reset_btn.setEnabled(False)
                self.refresh()
                return
            self.tmpl_btn.setEnabled(True)
            self.reset_btn.setEnabled(True)

            def flow_box():
                w = QtWidgets.QWidget()
                FlowLayout(w)
                return w

            a_lbl = QtWidgets.QLabel("🔊 Audio")
            a_lbl.setObjectName("kindlbl")
            a_box = flow_box()
            if not mf.audio:
                a_box.layout().addWidget(QtWidgets.QLabel("(none)"))
            for i, _ in enumerate(mf.audio):
                c = Chip()
                c.clicked.connect(lambda i=i: self._set_default("audio", i))
                c.keepToggled.connect(lambda v, i=i: self._set_keep("audio", i, v))
                a_box.layout().addWidget(c)
                self.audio_chips.append(c)

            s_lbl = QtWidgets.QLabel("💬 Subs")
            s_lbl.setObjectName("kindlbl")
            s_box = flow_box()
            if not mf.subs:
                s_box.layout().addWidget(QtWidgets.QLabel("(none)"))
            else:
                self.none_chip = Chip(with_checkbox=False)
                self.none_chip.clicked.connect(lambda: self._set_default("subtitle", None))
                s_box.layout().addWidget(self.none_chip)
            for i, _ in enumerate(mf.subs):
                c = Chip()
                c.clicked.connect(lambda i=i: self._set_default("subtitle", i))
                c.keepToggled.connect(lambda v, i=i: self._set_keep("subtitle", i, v))
                s_box.layout().addWidget(c)
                self.sub_chips.append(c)

            self.grid.addWidget(a_lbl, 0, 0, Qt.AlignTop)
            self.grid.addWidget(a_box, 0, 1)
            self.grid.addWidget(s_lbl, 1, 0, Qt.AlignTop)
            self.grid.addWidget(s_box, 1, 1)
            self.refresh()

        def refresh(self):
            mf = self.mf
            for kind, chips in (("audio", self.audio_chips), ("subtitle", self.sub_chips)):
                eff, orig, keep = mf.eff_flags(kind), mf.orig_flags(kind), mf.keep(kind)
                for t, c, e, o, k in zip(mf.tracks(kind), chips, eff, orig, keep):
                    c.set_state(t.chip_text(e), e, k, changed=(e != o and k), tip=t.tooltip())
            if self.none_chip:
                is_none = mf.eff_default("subtitle") is None
                was_none = not any(mf.orig_flags("subtitle"))
                self.none_chip.set_state(("★ " if is_none else "") + "None", is_none,
                                         changed=is_none != was_none,
                                         tip="No default subtitle — subs stay available but won't auto-play")
            dirty = mf.is_dirty()
            if dirty:
                self.status, self.status_msg = "", ""
            self.setProperty("dirty", "true" if dirty else "false")
            self.setProperty("status", self.status)
            if self.status == "ok":
                txt, color = f"✓ {self.status_msg}", GREEN
            elif self.status == "fail":
                txt, color = f"✗ {self.status_msg}", RED
            elif dirty:
                txt, color = mf.summary(), ORANGE_TXT
            elif mf.error:
                txt, color = "", ""
            else:
                txt, color = "No changes", ""
            if mf.note:
                txt += f"\n⚠ {mf.note}"
            self.summary.setText(txt)
            self.summary.setStyleSheet(f"color: {color};" if color else "color: palette(mid);")
            self.reset_btn.setEnabled(dirty)
            repolish(self)

        def _set_default(self, kind, idx):
            self.mf.set_default(kind, idx)
            self.refresh()
            self.changed.emit()

        def _set_keep(self, kind, idx, v):
            if not self.mf.set_keep(kind, idx, v):
                self.message.emit("A file must keep at least one audio track.")
            self.refresh()
            self.changed.emit()

        def _reset(self):
            self.mf.reset()
            self.refresh()
            self.changed.emit()

        def _sel_changed(self, v):
            self.setProperty("sel", "true" if v else "false")
            repolish(self)
            self.changed.emit()

        def set_media(self, mf, status="", msg=""):
            self.mf = mf
            self.build()
            self.status, self.status_msg = status, msg
            self.refresh()

        def set_result(self, status, msg):
            self.status, self.status_msg = status, msg
            self.refresh()

    # ── workers ────────────────────────────────────────────────────────────
    class ProbeWorker(QThread):
        progress = Signal(int, int)
        finishedProbe = Signal(list)

        def __init__(self, root: Path, recursive: bool, lister=list_videos, reader=probe_file):
            super().__init__()
            self.root, self.recursive = root, recursive
            self.lister, self.reader = lister, reader

        def run(self):
            try:
                paths = self.lister(self.root, self.recursive)
            except OSError as e:
                self.finishedProbe.emit([str(e)])
                return
            results: list = [None] * len(paths)
            self.progress.emit(0, len(paths))
            done = 0
            with ThreadPoolExecutor(max_workers=min(6, (os.cpu_count() or 2) + 2)) as ex:
                futs = {ex.submit(self.reader, p, self.root): i for i, p in enumerate(paths)}
                for f in as_completed(futs):
                    results[futs[f]] = f.result()
                    done += 1
                    self.progress.emit(done, len(paths))
            self.finishedProbe.emit(results)

    class ApplyWorker(QThread):
        progress = Signal(int, int, int, str)      # index, total, pct, name
        fileDone = Signal(object, bool, str, object)
        logLine = Signal(str)

        def __init__(self, jobs):
            super().__init__()
            self.jobs = jobs                        # list of (row, mf)
            self.cancel_ev = threading.Event()
            self.holder: dict = {}

        def cancel(self):
            self.cancel_ev.set()
            p = self.holder.get("proc")
            if p and p.poll() is None:
                try:
                    p.terminate()
                except OSError:
                    pass

        def run(self):
            total = len(self.jobs)
            for k, (row, mf) in enumerate(self.jobs):
                if self.cancel_ev.is_set():
                    self.fileDone.emit(row, False, "Cancelled — not changed", None)
                    continue
                self.progress.emit(k, total, 0, mf.rel)
                self.logLine.emit(f"▶ {mf.rel}: {mf.summary()}")
                try:
                    msg = apply_file(mf, lambda p, k=k: self.progress.emit(k, total, p, mf.rel),
                                     self.cancel_ev, self.holder)
                    new = probe_file(mf.path, None)
                    new.rel = mf.rel
                    self.logLine.emit(f"  ✓ {msg}")
                    self.fileDone.emit(row, True, "Updated — " + msg, new)
                except Cancelled:
                    self.logLine.emit("  ✗ cancelled (original untouched)")
                    self.fileDone.emit(row, False, "Cancelled — original untouched", None)
                except Exception as e:  # noqa: BLE001
                    self.logLine.emit(f"  ✗ {e}")
                    self.fileDone.emit(row, False, str(e), None)
            self.progress.emit(total, total, 100, "")

    # ── dependencies ───────────────────────────────────────────────────────
    class DepWorker(QThread):
        line = Signal(str)
        finishedDeps = Signal(bool)

        def __init__(self, action, pkgs):
            super().__init__()
            self.action, self.pkgs = action, pkgs

        def run(self):
            plan = dep_plan(self.action, self.pkgs, full=True)
            if not plan.cmds:
                self.line.emit(plan.note or "Nothing to do.")
                if plan.manual:
                    self.line.emit(plan.manual)
                self.finishedDeps.emit(False)
                return
            ok = True
            for cmd in plan.cmds:
                shown = " ".join(Path(cmd[0]).name if i == 0 else a for i, a in enumerate(cmd))
                self.line.emit(f"$ {shown}")
                try:
                    rc = run_stream(cmd, self.line.emit, plan.env)
                except OSError as e:
                    self.line.emit(f"✗ {e}")
                    ok = False
                    continue
                msg = explain_exit(plan.manager, rc)
                benign = msg in ("already up to date", "already installed")
                self.line.emit(("✓ " if rc == 0 or benign else "✗ ") + msg)
                ok = ok and (rc == 0 or benign)
            self.finishedDeps.emit(ok)

    class DepsDialog(QtWidgets.QDialog):
        def __init__(self, parent=None, startup=False):
            super().__init__(parent)
            self.startup = startup
            self.worker = None
            self.setWindowTitle(f"{APP_NAME} — Dependencies")
            self.resize(820, 600)
            v = QtWidgets.QVBoxLayout(self)

            self.intro = QtWidgets.QLabel()
            self.intro.setWordWrap(True)
            v.addWidget(self.intro)

            self.table = QtWidgets.QTableWidget(len(TOOL_NAMES), 4)
            self.table.setHorizontalHeaderLabels(["Tool", "Status", "Version", "Location"])
            self.table.verticalHeader().setVisible(False)
            self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
            self.table.setSelectionMode(QtWidgets.QAbstractItemView.NoSelection)
            hh = self.table.horizontalHeader()
            for c in range(3):
                hh.setSectionResizeMode(c, QtWidgets.QHeaderView.ResizeToContents)
            hh.setSectionResizeMode(3, QtWidgets.QHeaderView.Stretch)
            v.addWidget(self.table)

            self.mgr_lbl = QtWidgets.QLabel()
            self.mgr_lbl.setWordWrap(True)
            self.mgr_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            v.addWidget(self.mgr_lbl)

            h = QtWidgets.QHBoxLayout()
            self.install_btn = QtWidgets.QPushButton("⬇ Install missing")
            self.install_btn.clicked.connect(lambda: self.run_action("install"))
            self.update_btn = QtWidgets.QPushButton("⟳ Update")
            self.update_btn.setToolTip("Upgrade ffmpeg and MKVToolNix to the latest version "
                                       "your package manager offers")
            self.update_btn.clicked.connect(lambda: self.run_action("update"))
            self.recheck_btn = QtWidgets.QPushButton("Recheck")
            self.recheck_btn.clicked.connect(self.refresh)
            self.copy_btn = QtWidgets.QPushButton("Copy command")
            self.copy_btn.clicked.connect(self._copy_manual)
            self.term_btn = QtWidgets.QPushButton("Open in Terminal")
            self.term_btn.clicked.connect(self._open_terminal)
            for b in (self.install_btn, self.update_btn, self.recheck_btn, self.copy_btn, self.term_btn):
                h.addWidget(b)
            h.addStretch(1)
            v.addLayout(h)

            self.log = QtWidgets.QPlainTextEdit()
            self.log.setReadOnly(True)
            self.log.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.FixedFont))
            self.log.setPlaceholderText("Package manager output appears here.")
            v.addWidget(self.log, 1)

            bb = QtWidgets.QHBoxLayout()
            bb.addStretch(1)
            if startup:
                self.quit_btn = QtWidgets.QPushButton("Quit")
                self.quit_btn.clicked.connect(self.reject)
                self.ok_btn = QtWidgets.QPushButton("Continue")
                bb.addWidget(self.quit_btn)
            else:
                self.quit_btn = None
                self.ok_btn = QtWidgets.QPushButton("Close")
            self.ok_btn.setDefault(True)
            self.ok_btn.clicked.connect(self.accept)
            bb.addWidget(self.ok_btn)
            v.addLayout(bb)

            self._manual = ""
            self.refresh()

        def refresh(self):
            missing = detect_tools()
            for r, name in enumerate(TOOL_NAMES):
                path = TOOLS.get(name)
                cells = [name, "✓ found" if path else "✗ missing",
                         tool_version(name) if path else "", path or ""]
                for c, txt in enumerate(cells):
                    it = QtWidgets.QTableWidgetItem(txt)
                    if c == 1:
                        it.setForeground(QtGui.QColor(GREEN if path else RED))
                    self.table.setItem(r, c, it)
            self.table.resizeRowsToContents()
            self.table.setFixedHeight(self.table.horizontalHeader().height()
                                      + sum(self.table.rowHeight(i) for i in range(self.table.rowCount())) + 4)

            pkgs = missing_packages(missing)
            if missing:
                self.intro.setText(f"<b>Some required tools are missing:</b> {', '.join(missing)}.<br>"
                                   "Press <b>Install missing</b> to install them."
                                   + ("<br><span style='color:gray'>The Music Tags tab works without them "
                                      "— press <b>Continue anyway</b> to use it.</span>"
                                      if self.startup else ""))
            else:
                self.intro.setText("<b>All required tools are installed.</b> "
                                   "Use <b>Update</b> to get the latest versions.")

            plan = dep_plan("install" if pkgs else "update",
                            pkgs or list(PKG_TOOLS), full=False)
            mgr = MANAGER_NAMES.get(plan.manager or "", None)
            txt = f"Package manager: <b>{mgr}</b>" if mgr else "Package manager: <b>none found</b>"
            if plan.note:
                txt += "<br>" + plan.note.replace("\n", "<br>")
            if plan.manual and not plan.cmds:
                txt += f"<br><code>{plan.manual.replace('<', '&lt;')}</code>"
            self.mgr_lbl.setText(txt)
            self._manual = plan.manual

            can_run = bool(plan.cmds) or (plan.manager is not None and not pkgs)
            self.install_btn.setVisible(bool(pkgs))
            self.install_btn.setEnabled(bool(pkgs) and bool(plan.cmds))
            self.update_btn.setVisible(not pkgs)
            self.update_btn.setEnabled(not pkgs and can_run)
            self.copy_btn.setVisible(bool(plan.manual))
            self.term_btn.setVisible(IS_MAC and bool(plan.manual) and not plan.cmds)
            if self.startup:
                self.ok_btn.setText("Continue anyway" if missing else "Continue")
            return missing

        def run_action(self, action):
            missing = detect_tools()
            pkgs = missing_packages(missing) if action == "install" else list(PKG_TOOLS)
            self.log.appendPlainText(f"── {action.capitalize()} {' '.join(pkgs)} ──")
            self._set_busy(True)
            self.worker = DepWorker(action, pkgs)
            self.worker.line.connect(self._append)
            self.worker.finishedDeps.connect(self._done)
            self.worker.start()

        def _append(self, line):
            self.log.appendPlainText(line)
            sb = self.log.verticalScrollBar()
            sb.setValue(sb.maximum())

        def _done(self, ok):
            self.worker.wait()
            self.worker = None
            self._set_busy(False)
            missing = self.refresh()
            if missing:
                self.log.appendPlainText(f"Still missing: {', '.join(missing)}")
            else:
                self.log.appendPlainText("All tools present ✓")

        def _set_busy(self, busy):
            for b in (self.install_btn, self.update_btn, self.recheck_btn, self.ok_btn):
                b.setEnabled(not busy)
            if self.quit_btn:
                self.quit_btn.setEnabled(not busy)
            if busy:
                self.install_btn.setText("Working…" if self.install_btn.isVisible() else "⬇ Install missing")
                self.update_btn.setText("Working…" if self.update_btn.isVisible() else "⟳ Update")
            else:
                self.install_btn.setText("⬇ Install missing")
                self.update_btn.setText("⟳ Update")

        def _copy_manual(self):
            QtWidgets.QApplication.clipboard().setText(self._manual)
            self.log.appendPlainText("Command copied to clipboard.")

        def _open_terminal(self):
            cmd = self._manual.replace("\\", "\\\\").replace('"', '\\"')
            subprocess.Popen(["osascript", "-e", f'tell application "Terminal" to do script "{cmd}"',
                              "-e", 'tell application "Terminal" to activate'])

        def reject(self):
            if self.worker:
                return          # don't close mid-install
            super().reject()

        def accept(self):
            if self.worker:
                return
            super().accept()

    # ── music tags tab ─────────────────────────────────────────────────────
    MUSIC_COLS = ([("file", "File")] + TAG_FIELDS
                  + [("cover", "Cover"), ("format", "Format"), ("length", "Length")])
    MUSIC_WIDTHS = {"file": 260, "title": 200, "artist": 160, "album": 170, "albumartist": 140,
                    "year": 60, "track": 60, "disc": 50, "genre": 100, "composer": 130,
                    "comment": 150, "cover": 55, "format": 130, "length": 60}
    IMAGE_FILTER = "Images (*.jpg *.jpeg *.png *.webp *.bmp *.gif)"

    def fmt_len(sec: float) -> str:
        if not sec:
            return ""
        s = int(round(sec))
        h, rem = divmod(s, 3600)
        m, s = divmod(rem, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

    def fmt_size(n: int) -> str:
        return f"{n / 1024 / 1024:.1f} MB" if n >= 1024 * 1024 else f"{max(1, n // 1024)} KB"

    def fmt_audio(af: AudioFile, long=False) -> str:
        bits = [af.fmt]
        if af.sample_rate:
            bits.append(f"{af.sample_rate / 1000:g} kHz")
        if long and af.bitrate:
            bits.append(f"{af.bitrate // 1000} kbps")
        return " · ".join(b for b in bits if b)

    class MusicModel(QtCore.QAbstractTableModel):
        cellEdited = Signal()           # an edit made directly in the table

        def __init__(self):
            super().__init__()
            self.files: list[AudioFile] = []
            self._rows: dict[int, int] = {}

        def set_files(self, files):
            self.beginResetModel()
            self.files = files
            self._rows = {id(af): i for i, af in enumerate(files)}
            self.endResetModel()

        def replace(self, row, af):
            self.files[row] = af
            self._rows = {id(a): i for i, a in enumerate(self.files)}
            self.row_changed(row)

        def row_changed(self, row):
            self.dataChanged.emit(self.index(row, 0), self.index(row, len(MUSIC_COLS) - 1))

        def files_changed(self, afs):
            for af in afs:
                r = self._rows.get(id(af))
                if r is not None:
                    self.row_changed(r)

        def rowCount(self, parent=QtCore.QModelIndex()):
            return 0 if parent.isValid() else len(self.files)

        def columnCount(self, parent=QtCore.QModelIndex()):
            return 0 if parent.isValid() else len(MUSIC_COLS)

        def headerData(self, section, orient, role=Qt.DisplayRole):
            if orient == Qt.Horizontal and role == Qt.DisplayRole:
                return MUSIC_COLS[section][1]
            return None

        def flags(self, idx):
            f = super().flags(idx)
            if MUSIC_COLS[idx.column()][0] in TAG_KEYS and not self.files[idx.row()].error:
                f |= Qt.ItemIsEditable
            return f

        def _text(self, af, key):
            if key == "file":
                return af.rel
            if key in TAG_KEYS:
                return af.tags.get(key, "")
            if af.error:
                return ""
            if key == "cover":
                return ("✓" if af.cover() else "") if af.art_supported else "—"
            if key == "format":
                return fmt_audio(af)
            if key == "length":
                return fmt_len(af.duration)
            return ""

        def sort_key(self, row, col):
            af, key = self.files[row], MUSIC_COLS[col][0]
            if key in ("track", "disc"):
                try:
                    n = split_num(af.tags.get(key, ""))[0]
                except ValueError:
                    n = ""
                return (0, int(n)) if n else (1, 0)
            if key == "length":
                return (0, af.duration)
            s = self._text(af, key)
            return (s == "", _natural_key(s))

        def data(self, idx, role=Qt.DisplayRole):
            af, key = self.files[idx.row()], MUSIC_COLS[idx.column()][0]
            if role == Qt.DisplayRole:
                t = self._text(af, key)
                return t.replace("\n", " ⏎ ") if key == "comment" else t
            if role == Qt.EditRole:
                return self._text(af, key)
            if role == Qt.ForegroundRole:
                if af.error or (key == "file" and af.status == "fail"):
                    return QtGui.QColor(RED)
                if ((key in TAG_KEYS and af.tags.get(key, "") != af.orig.get(key, ""))
                        or (key == "cover" and af.art_set) or (key == "file" and af.is_dirty())):
                    return QtGui.QColor(ORANGE_TXT)
                if key == "file" and af.status == "ok":
                    return QtGui.QColor(GREEN)
                return None
            if role == Qt.FontRole and key == "file" and af.is_dirty():
                f = QtGui.QFont()
                f.setBold(True)
                return f
            if role == Qt.TextAlignmentRole and key in ("year", "track", "disc", "cover", "length"):
                return int(Qt.AlignCenter)
            if role == Qt.ToolTipRole:
                if key == "file":
                    lines = [str(af.path)]
                    if af.error:
                        lines.append(f"⚠ Could not read tags: {af.error}")
                    elif af.is_dirty():
                        lines.append("Pending: " + af.summary())
                    elif af.status_msg:
                        lines.append(("✓ " if af.status == "ok" else "✗ ") + af.status_msg)
                    return "\n".join(lines)
                if key == "cover" and not af.art_supported and not af.error:
                    return "Cover art isn't supported for WMA files"
                if key in TAG_KEYS:
                    t = af.tags.get(key, "")
                    if t != af.orig.get(key, ""):
                        return f"{t}\n(was: {af.orig.get(key, '') or 'empty'})"
                    return t or None
            return None

        def setData(self, idx, value, role=Qt.EditRole):
            if role != Qt.EditRole:
                return False
            af, key = self.files[idx.row()], MUSIC_COLS[idx.column()][0]
            value = str(value or "")
            if key in ("track", "disc"):
                try:
                    value = join_num(*split_num(value))
                except ValueError:
                    return False
            if af.tags.get(key, "") == value:
                return False
            af.tags[key] = value
            af.status = af.status_msg = ""
            self.row_changed(idx.row())
            self.cellEdited.emit()
            return True

    class MusicProxy(QtCore.QSortFilterProxyModel):
        def lessThan(self, a, b):
            m = self.sourceModel()
            return m.sort_key(a.row(), a.column()) < m.sort_key(b.row(), b.column())

    class TagField(QtWidgets.QWidget):
        """One editable tag in the side panel. Shows ‹different values› for a mixed selection."""
        edited = Signal(str, str)

        def __init__(self, key, multiline=False):
            super().__init__()
            self.key, self.multiline, self._loading = key, multiline, False
            h = QtWidgets.QHBoxLayout(self)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(2)
            if multiline:
                self.ed = QtWidgets.QPlainTextEdit()
                self.ed.setTabChangesFocus(True)
                self.ed.setFixedHeight(int(self.fontMetrics().lineSpacing() * 3.6))
                self.ed.textChanged.connect(self._changed)
            else:
                self.ed = QtWidgets.QLineEdit()
                self.ed.textEdited.connect(self._changed)
                if key in ("track", "disc"):
                    self.ed.setValidator(QtGui.QRegularExpressionValidator(
                        QtCore.QRegularExpression(r"\d*(/\d*)?"), self.ed))
                    self.ed.setToolTip("A number, or number/total — e.g. 3 or 3/12")
                elif key not in SINGLE_VALUE:
                    self.ed.setToolTip(f"Separate several values with “{MULTI_SEP.strip()}”")
            self.ed.setObjectName("tagedit")
            self.clr = QtWidgets.QToolButton()
            self.clr.setText("✕")
            self.clr.setAutoRaise(True)
            self.clr.setToolTip("Clear this field on the selected file(s)")
            self.clr.clicked.connect(self._clear)
            h.addWidget(self.ed, 1)
            h.addWidget(self.clr, 0, Qt.AlignTop)

        def text(self):
            return self.ed.toPlainText() if self.multiline else self.ed.text()

        def _set_text(self, t):
            if self.text() != t:
                if self.multiline:
                    self.ed.setPlainText(t)
                else:
                    self.ed.setText(t)

        def load(self, values: set, changed: bool, enabled: bool):
            self._loading = True
            mixed = len(values) > 1
            val = "" if mixed else next(iter(values), "")
            self._set_text(val)
            self.ed.setPlaceholderText("‹different values›" if mixed else "")
            self.clr.setEnabled(enabled and (mixed or bool(val)))
            self.ed.setProperty("changed", "true" if changed else "false")
            repolish(self.ed)
            self.setEnabled(enabled)
            self._loading = False

        def _changed(self, *_):
            if not self._loading:
                self.edited.emit(self.key, self.text())

        def _clear(self):
            self._loading = True
            self._set_text("")
            self._loading = False
            self.edited.emit(self.key, "")

    class CoverLabel(QtWidgets.QLabel):
        imageDropped = Signal(str)

        def __init__(self):
            super().__init__()
            self.setObjectName("cover")
            self.setAlignment(Qt.AlignCenter)
            self.setFixedSize(190, 190)
            self.setAcceptDrops(True)
            self.setWordWrap(True)

        def dragEnterEvent(self, e):
            if self.isEnabled() and e.mimeData().hasUrls():
                e.acceptProposedAction()

        def dropEvent(self, e):
            for u in e.mimeData().urls():
                if u.isLocalFile():
                    self.imageDropped.emit(u.toLocalFile())
                    e.acceptProposedAction()
                    return

    class SaveWorker(QThread):
        progress = Signal(int, int, str)
        fileDone = Signal(int, bool, str, object)
        logLine = Signal(str)

        def __init__(self, jobs):
            super().__init__()
            self.jobs = jobs                        # list of (row, AudioFile)

        def run(self):
            total = len(self.jobs)
            for k, (row, af) in enumerate(self.jobs):
                self.progress.emit(k, total, af.rel)
                try:
                    msg = write_audio(af)
                    new = read_audio(af.path)
                    new.rel = af.rel
                    new.status, new.status_msg = "ok", "Saved — " + msg
                    self.logLine.emit(f"  ✓ {af.rel}: {msg}")
                    self.fileDone.emit(row, True, msg, new)
                except Exception as e:  # noqa: BLE001
                    self.logLine.emit(f"  ✗ {af.rel}: {e}")
                    self.fileDone.emit(row, False, str(e), None)
            self.progress.emit(total, total, "")

    class MusicPage(QtWidgets.QWidget):
        titleChanged = Signal()

        def __init__(self, settings, log):
            super().__init__()
            self.settings, self.log = settings, log
            self.root: Path | None = None
            self.probe_worker = None
            self.save_worker = None
            self.sel_files: list[AudioFile] = []
            self.model = MusicModel()
            v = QtWidgets.QVBoxLayout(self)
            v.setContentsMargins(0, 0, 0, 0)
            v.setSpacing(0)

            tb = QtWidgets.QToolBar()
            tb.setToolButtonStyle(Qt.ToolButtonTextOnly)
            self.act_open = tb.addAction("📂 Open folder…", self.choose_folder)
            self.act_open.setShortcut(QtGui.QKeySequence.Open)
            self.act_rescan = tb.addAction("⟳ Rescan", self.rescan)
            self.act_rescan.setShortcut(QtGui.QKeySequence.Refresh)
            self.recursive_cb = QtWidgets.QCheckBox("Include subfolders")
            self.recursive_cb.setChecked(settings.value("music_recursive", False, type=bool))
            self.recursive_cb.toggled.connect(self._recursive_toggled)
            tb.addSeparator()
            tb.addWidget(self.recursive_cb)
            tb.addSeparator()
            self.search = QtWidgets.QLineEdit()
            self.search.setPlaceholderText("Filter…")
            self.search.setClearButtonEnabled(True)
            self.search.setMaximumWidth(280)
            self.search.setToolTip("Show only files whose name or tags contain this text")
            tb.addWidget(self.search)
            v.addWidget(tb)

            if not HAVE_MUTAGEN:
                for a in (self.act_open, self.act_rescan):
                    a.setEnabled(False)
                lbl = QtWidgets.QLabel("Editing music tags needs the <b>mutagen</b> package.<br><br>"
                                       "<code>pip install mutagen</code><br><br>then restart the app.")
                lbl.setAlignment(Qt.AlignCenter)
                lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
                v.addWidget(lbl, 1)
                self.save_btn = None
                return

            self.proxy = MusicProxy()
            self.proxy.setSourceModel(self.model)
            self.proxy.setFilterKeyColumn(-1)
            self.proxy.setFilterCaseSensitivity(Qt.CaseInsensitive)
            self.search.textChanged.connect(self.proxy.setFilterFixedString)
            self.model.cellEdited.connect(self._cell_edited)

            self.table = QtWidgets.QTableView()
            self.table.setModel(self.proxy)
            self.table.setSortingEnabled(True)
            self.table.sortByColumn(0, Qt.AscendingOrder)
            self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
            self.table.setSelectionMode(QtWidgets.QAbstractItemView.ExtendedSelection)
            self.table.setEditTriggers(QtWidgets.QAbstractItemView.DoubleClicked
                                       | QtWidgets.QAbstractItemView.EditKeyPressed)
            self.table.setAlternatingRowColors(True)
            self.table.setWordWrap(False)
            self.table.verticalHeader().setVisible(False)
            self.table.verticalHeader().setDefaultSectionSize(int(self.fontMetrics().height() * 1.7))
            hh = self.table.horizontalHeader()
            hh.setSectionsMovable(True)
            hh.setHighlightSections(False)
            for c, (key, _) in enumerate(MUSIC_COLS):
                self.table.setColumnWidth(c, MUSIC_WIDTHS.get(key, 100))
            state = settings.value("music_header")
            if state is not None:
                hh.restoreState(state)
            self.table.selectionModel().selectionChanged.connect(self._sel_changed)

            self.stack = QtWidgets.QStackedWidget()
            empty = QtWidgets.QLabel("🎵  Open a folder with music (Ctrl+O) or drag one here\n\n"
                                     "Select one or more files to edit their tags · double-click a cell to edit it\n"
                                     + " ".join(sorted(AUDIO_EXTS)))
            empty.setAlignment(Qt.AlignCenter)
            empty.setStyleSheet("color: palette(mid);")
            self.stack.addWidget(empty)
            self.stack.addWidget(self.table)

            panel_scroll = QtWidgets.QScrollArea()
            panel_scroll.setWidgetResizable(True)
            panel_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            panel_scroll.setWidget(self._build_panel())
            panel_scroll.setMinimumWidth(340)

            split = QtWidgets.QSplitter(Qt.Horizontal)
            split.addWidget(self.stack)
            split.addWidget(panel_scroll)
            split.setStretchFactor(0, 1)
            split.setStretchFactor(1, 0)
            split.setSizes([1020, 380])
            split.setChildrenCollapsible(False)
            v.addWidget(split, 1)

            bottom = QtWidgets.QWidget()
            bl = QtWidgets.QHBoxLayout(bottom)
            bl.setContentsMargins(10, 6, 10, 8)
            self.status_lbl = QtWidgets.QLabel("")
            self.progress = QtWidgets.QProgressBar()
            self.progress.setFixedWidth(300)
            self.progress.setVisible(False)
            self.reset_all_btn = QtWidgets.QPushButton("↺ Reset all")
            self.reset_all_btn.setToolTip("Discard every pending tag change")
            self.reset_all_btn.clicked.connect(self.reset_all)
            self.save_btn = QtWidgets.QPushButton("Save changes")
            self.save_btn.setObjectName("apply")
            self.save_btn.setShortcut(QtGui.QKeySequence.Save)
            self.save_btn.setToolTip("Write all pending tag changes to the files (Ctrl+S)")
            self.save_btn.clicked.connect(self.save_changes)
            bl.addWidget(self.status_lbl, 1)
            bl.addWidget(self.progress)
            bl.addWidget(self.reset_all_btn)
            bl.addWidget(self.save_btn)
            v.addWidget(bottom)

            self._load_panel()
            self._update_ui()

        # ── side panel ─────────────────────────────────────────────────────
        def _build_panel(self):
            w = QtWidgets.QWidget()
            v = QtWidgets.QVBoxLayout(w)
            v.setContentsMargins(8, 8, 8, 8)
            self.panel_head = QtWidgets.QLabel()
            self.panel_head.setObjectName("panelhead")
            self.panel_head.setWordWrap(True)
            v.addWidget(self.panel_head)

            g = QtWidgets.QGroupBox("Cover art")
            gl = QtWidgets.QVBoxLayout(g)
            self.cover_lbl = CoverLabel()
            self.cover_lbl.imageDropped.connect(self._set_cover_from_file)
            gl.addWidget(self.cover_lbl, 0, Qt.AlignHCenter)
            self.cover_info = QtWidgets.QLabel()
            self.cover_info.setAlignment(Qt.AlignCenter)
            self.cover_info.setWordWrap(True)
            gl.addWidget(self.cover_info)
            h = QtWidgets.QHBoxLayout()
            self.cover_replace = QtWidgets.QPushButton("Replace…")
            self.cover_replace.setToolTip("Set a new front cover on the selected file(s).\n"
                                          "Replaces every embedded image. You can also drop an image on the box.")
            self.cover_replace.clicked.connect(self._replace_cover)
            self.cover_export = QtWidgets.QPushButton("Export…")
            self.cover_export.setToolTip("Save the cover image to a file")
            self.cover_export.clicked.connect(self._export_cover)
            self.cover_remove = QtWidgets.QPushButton("Remove")
            self.cover_remove.setToolTip("Remove all embedded images from the selected file(s)")
            self.cover_remove.clicked.connect(self._remove_cover)
            for b in (self.cover_replace, self.cover_export, self.cover_remove):
                h.addWidget(b)
            gl.addLayout(h)
            v.addWidget(g)

            g2 = QtWidgets.QGroupBox("Tags")
            form = QtWidgets.QFormLayout(g2)
            form.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
            self.fields: dict[str, TagField] = {}
            for key, label in TAG_FIELDS:
                f = TagField(key, multiline=(key == "comment"))
                f.edited.connect(self._field_edited)
                form.addRow(label + ":", f)
                self.fields[key] = f
            v.addWidget(g2)

            g3 = QtWidgets.QGroupBox("File")
            l3 = QtWidgets.QVBoxLayout(g3)
            self.file_info = QtWidgets.QLabel()
            self.file_info.setWordWrap(True)
            self.file_info.setTextInteractionFlags(Qt.TextSelectableByMouse)
            l3.addWidget(self.file_info)
            v.addWidget(g3)

            self.revert_btn = QtWidgets.QPushButton("↺ Revert selected")
            self.revert_btn.setToolTip("Discard pending changes for the selected file(s)")
            self.revert_btn.clicked.connect(self._revert_selected)
            v.addWidget(self.revert_btn)
            v.addStretch(1)
            return w

        def _load_panel(self):
            sel = self.sel_files
            n = len(sel)
            if not n:
                self.panel_head.setText("No file selected")
            elif n == 1:
                self.panel_head.setText(sel[0].path.name)
            else:
                self.panel_head.setText(f"{n} files selected")
            for key, f in self.fields.items():
                f.load({af.tags.get(key, "") for af in sel},
                       any(af.tags.get(key, "") != af.orig.get(key, "") for af in sel), bool(n))
            self._load_cover()
            if n == 1:
                af = sel[0]
                try:
                    size = fmt_size(af.path.stat().st_size)
                except OSError:
                    size = "?"
                self.file_info.setText(f"{fmt_audio(af, long=True)}<br>{fmt_len(af.duration)} · {size}"
                                       f"<br><span style='color:gray'>{af.path}</span>")
            elif n:
                fmts = sorted({af.fmt for af in sel})
                self.file_info.setText(f"{n} files · {fmt_len(sum(af.duration for af in sel))} total"
                                       f"<br>{', '.join(fmts)}")
            else:
                self.file_info.setText("")
            self.revert_btn.setEnabled(any(af.is_dirty() for af in sel))

        def _load_cover(self):
            sel = self.sel_files
            arts = [af for af in sel if af.art_supported]
            covers = [af.cover() for af in arts]
            distinct = {c[0] if c else None for c in covers}
            lbl, info = self.cover_lbl, ""
            lbl.setPixmap(QtGui.QPixmap())
            single = covers[0] if len(distinct) == 1 and covers else None
            if not sel:
                lbl.setText("")
            elif not arts:
                lbl.setText("Cover art isn't supported for WMA")
            elif len(distinct) > 1:
                lbl.setText("‹different covers›")
            elif single is None:
                lbl.setText("No cover\n\nDrop an image here")
            else:
                data, mime = single
                img = QtGui.QImage.fromData(data)
                if img.isNull():
                    lbl.setText("Can't display this image")
                else:
                    pm = QtGui.QPixmap.fromImage(img)
                    dpr = lbl.devicePixelRatioF()
                    pm = pm.scaled(int((lbl.width() - 4) * dpr), int((lbl.height() - 4) * dpr),
                                   Qt.KeepAspectRatio, Qt.SmoothTransformation)
                    pm.setDevicePixelRatio(dpr)
                    lbl.setPixmap(pm)
                    info = f"{mime.split('/')[-1].upper()} · {img.width()}×{img.height()} · {fmt_size(len(data))}"
                extra = sum(len(af.pictures) - 1 for af in arts if not af.art_set and af.pictures)
                if extra and len(arts) == 1:
                    info += f"<br>+{extra} more embedded image(s)"
            skipped = len(sel) - len(arts)
            if arts and skipped:
                info += f"<br>{skipped} WMA file(s) can't have cover art"
            self.cover_info.setText(info)
            lbl.setProperty("changed", "true" if any(af.art_set for af in arts) else "false")
            repolish(lbl)
            self.cover_lbl.setEnabled(bool(arts))
            self.cover_replace.setEnabled(bool(arts))
            self.cover_export.setEnabled(single is not None)
            self.cover_remove.setEnabled(any(c for c in covers))

        def _field_edited(self, key, value):
            for af in self.sel_files:
                af.tags[key] = value
                af.status = af.status_msg = ""
            self.model.files_changed(self.sel_files)
            f = self.fields[key]
            f.load({value} if self.sel_files else set(),
                   any(af.tags.get(key, "") != af.orig.get(key, "") for af in self.sel_files),
                   bool(self.sel_files))
            self.revert_btn.setEnabled(any(af.is_dirty() for af in self.sel_files))
            self._update_ui()

        def _cell_edited(self):
            self._load_panel()
            self._update_ui()

        def _sel_changed(self, *_):
            rows = sorted(self.proxy.mapToSource(i).row() for i in self.table.selectionModel().selectedRows())
            self.sel_files = [self.model.files[r] for r in rows if not self.model.files[r].error]
            self._load_panel()

        def _covers_changed(self, targets, what):
            for af in targets:
                af.status = af.status_msg = ""
            self.model.files_changed(targets)
            self._load_panel()
            self._update_ui()
            skipped = len(self.sel_files) - len(targets)
            self._flash(f"{what} on {len(targets)} file(s)"
                        + (f" · skipped {skipped} WMA file(s)" if skipped else ""))

        def _replace_cover(self):
            start = self.settings.value("cover_dir", str(self.root or Path.home()))
            p, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Choose a cover image", start, IMAGE_FILTER)
            if p:
                self.settings.setValue("cover_dir", str(Path(p).parent))
                self._set_cover_from_file(p)

        def _set_cover_from_file(self, p):
            try:
                data = Path(p).read_bytes()
            except OSError as e:
                self._flash(f"Could not read image: {e}")
                return
            mime = image_mime(data)
            if not mime:                    # convert anything else Qt can read to PNG / JPEG
                img = QtGui.QImage.fromData(data)
                if img.isNull():
                    self._flash(f"“{Path(p).name}” isn't an image the app can read.")
                    return
                buf = QtCore.QBuffer()
                buf.open(QtCore.QIODevice.WriteOnly)
                fmt = "PNG" if img.hasAlphaChannel() else "JPEG"
                img.save(buf, fmt, 92)
                data, mime = bytes(buf.data()), f"image/{fmt.lower()}"
            targets = [af for af in self.sel_files if af.art_supported]
            for af in targets:
                af.set_cover((data, mime))
            self._covers_changed(targets, "New cover set")

        def _remove_cover(self):
            targets = [af for af in self.sel_files if af.art_supported and af.cover()]
            for af in targets:
                af.set_cover(None)
            self._covers_changed(targets, "Cover removed")

        def _export_cover(self):
            covers = {af.cover() for af in self.sel_files if af.art_supported}
            if len(covers) != 1 or None in covers:
                return
            data, mime = covers.pop()
            ext = ".png" if mime == "image/png" else ".jpg"
            first = self.sel_files[0]
            name = (first.tags.get("album") or first.path.stem or "cover").replace("/", "-") + ext
            start = str(Path(self.settings.value("cover_dir", str(first.path.parent))) / name)
            p, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export cover", start, f"Image (*{ext})")
            if not p:
                return
            try:
                Path(p).write_bytes(data)
                self.settings.setValue("cover_dir", str(Path(p).parent))
                self._flash(f"Cover saved to {p}")
            except OSError as e:
                self._flash(f"Could not save cover: {e}")

        def _revert_selected(self):
            for af in self.sel_files:
                af.reset()
            self.model.files_changed(self.sel_files)
            self._load_panel()
            self._update_ui()

        def reset_all(self):
            for af in self.model.files:
                af.reset()
                af.status = af.status_msg = ""
            if self.model.files:
                self.model.dataChanged.emit(self.model.index(0, 0),
                                            self.model.index(len(self.model.files) - 1, len(MUSIC_COLS) - 1))
            self._load_panel()
            self._update_ui()

        # ── folder handling ────────────────────────────────────────────────
        def choose_folder(self):
            start = str(self.root or self.settings.value("music_last_folder", str(Path.home())))
            d = QtWidgets.QFileDialog.getExistingDirectory(self, "Choose a folder with music", start)
            if d:
                self.open_folder(Path(d))

        def open_paths(self, paths: list[Path]):
            for p in paths:
                if p.is_dir():
                    self.open_folder(p)
                    return
                if p.is_file():
                    self.open_folder(p.parent)
                    return

        def _recursive_toggled(self, v):
            self.settings.setValue("music_recursive", v)
            if self.root:
                self.rescan()

        def _confirm_discard(self) -> bool:
            n = self.dirty_count()
            if not n:
                return True
            return QtWidgets.QMessageBox.question(
                self, APP_NAME, f"Discard pending tag changes for {n} file(s)?",
                QtWidgets.QMessageBox.Discard | QtWidgets.QMessageBox.Cancel
            ) == QtWidgets.QMessageBox.Discard

        def open_folder(self, path: Path):
            if not HAVE_MUTAGEN or self.busy() or not self._confirm_discard():
                return
            self.root = path
            self.settings.setValue("music_last_folder", str(path))
            self.titleChanged.emit()
            self._start_probe()

        def rescan(self):
            if self.root and not self.busy() and self._confirm_discard():
                self._start_probe()

        def _start_probe(self):
            self.model.set_files([])
            self.sel_files = []
            self._load_panel()
            self.stack.setCurrentIndex(0)
            self.progress.setVisible(True)
            self.progress.setRange(0, 0)
            self.status_lbl.setText("Scanning…")
            self.probe_worker = ProbeWorker(self.root, self.recursive_cb.isChecked(), list_audio, read_audio)
            self.probe_worker.progress.connect(self._probe_progress)
            self.probe_worker.finishedProbe.connect(self._probe_done)
            self._update_ui()
            self.probe_worker.start()

        def _probe_progress(self, done, total):
            self.progress.setRange(0, max(total, 1))
            self.progress.setValue(done)
            self.status_lbl.setText(f"Reading tags… {done} / {total}")

        def _probe_done(self, results):
            self.probe_worker.wait()
            self.probe_worker = None
            self.progress.setVisible(False)
            if results and isinstance(results[0], str):
                QtWidgets.QMessageBox.warning(self, APP_NAME, f"Could not read folder:\n{results[0]}")
                results = []
            self.model.set_files(results)
            self.stack.setCurrentIndex(1 if results else 0)
            errs = sum(1 for af in results if af.error)
            if results:
                self._flash(f"Found {len(results)} audio file(s)" + (f", {errs} unreadable" if errs else ""))
            else:
                self._flash("No audio files found (" + " ".join(sorted(AUDIO_EXTS)) + ")")
            self._update_ui()

        # ── save ───────────────────────────────────────────────────────────
        def save_changes(self):
            jobs = [(i, af) for i, af in enumerate(self.model.files) if af.is_dirty()]
            if not jobs or self.busy():
                return
            self.log(f"── Saving tags for {len(jobs)} file(s) ──")
            self.save_worker = SaveWorker(jobs)
            self.save_worker.progress.connect(self._save_progress)
            self.save_worker.fileDone.connect(self._save_file_done)
            self.save_worker.logLine.connect(self.log)
            self.save_worker.finished.connect(self._save_finished)
            self._ok = self._fail = 0
            self.progress.setRange(0, len(jobs))
            self.progress.setValue(0)
            self.progress.setVisible(True)
            self._update_ui()
            self.save_worker.start()

        def _save_progress(self, k, total, name):
            self.progress.setValue(k)
            if name:
                self.status_lbl.setText(f"Saving {k + 1} / {total}: {name}")

        def _save_file_done(self, row, ok, msg, new):
            if ok:
                self._ok += 1
                self.model.replace(row, new)
            else:
                self._fail += 1
                af = self.model.files[row]
                af.status, af.status_msg = "fail", msg
                self.model.row_changed(row)

        def _save_finished(self):
            self.save_worker.wait()
            self.save_worker = None
            self.progress.setVisible(False)
            self._sel_changed()             # selected rows now hold the freshly read files
            self._update_ui()
            msg = f"Saved {self._ok} file(s)" + (f", {self._fail} failed (see the log)" if self._fail else "")
            self._flash(msg)

        # ── misc ───────────────────────────────────────────────────────────
        def busy(self) -> bool:
            return bool(self.probe_worker or self.save_worker)

        def dirty_count(self) -> int:
            return sum(af.is_dirty() for af in self.model.files)

        def _update_ui(self):
            busy = self.busy()
            n = self.dirty_count()
            self.save_btn.setText(f"Save changes ({n})" if n else "Save changes")
            self.save_btn.setEnabled(bool(n) and not busy)
            self.reset_all_btn.setEnabled(bool(n) and not busy)
            self.stack.setEnabled(not busy)
            self.panel_head.parentWidget().setEnabled(not busy)
            self.act_open.setEnabled(not busy)
            self.act_rescan.setEnabled(not busy and self.root is not None)
            self.recursive_cb.setEnabled(not busy)

        def _flash(self, msg):
            self.status_lbl.setText(msg)
            self.log(msg)

        def wait_idle(self):
            for w in (self.probe_worker, self.save_worker):
                if w:
                    w.wait(15000)

        def save_state(self):
            if HAVE_MUTAGEN:
                self.settings.setValue("music_header", self.table.horizontalHeader().saveState())

    # ── updates ────────────────────────────────────────────────────────────
    class UpdateCheckWorker(QThread):
        result = Signal(object)                 # ReleaseInfo, or an error string

        def run(self):
            try:
                self.result.emit(fetch_latest_release())
            except Exception as e:  # noqa: BLE001
                self.result.emit(str(e) or type(e).__name__)

    class UpdateDownloadWorker(QThread):
        progress = Signal(object, object)       # done, total (bytes — may exceed int32)
        result = Signal(object)                 # Path of the new app, or an error string

        def __init__(self, rel, stage):
            super().__init__()
            self.rel, self.stage = rel, stage
            self.cancel_ev = threading.Event()

        def run(self):
            try:
                archive = download_update(self.rel, self.stage, self.progress.emit, self.cancel_ev)
                new = extract_update(archive, self.stage)
                archive.unlink(missing_ok=True)
                self.result.emit(new)
            except Cancelled:
                self.result.emit("cancelled")
            except Exception as e:  # noqa: BLE001
                self.result.emit(str(e) or type(e).__name__)

    class UpdateDialog(QtWidgets.QDialog):
        def __init__(self, main, settings, rel=None):
            super().__init__(main)
            self.main, self.settings = main, settings
            self.rel: ReleaseInfo | None = None
            self.check_worker = self.dl_worker = None
            self.stage: Path | None = None
            self.setWindowTitle(f"{APP_NAME} — Updates")
            self.resize(620, 480)
            v = QtWidgets.QVBoxLayout(self)
            self.head = QtWidgets.QLabel()
            self.head.setWordWrap(True)
            v.addWidget(self.head)
            self.notes = QtWidgets.QTextBrowser()
            self.notes.setOpenExternalLinks(True)
            v.addWidget(self.notes, 1)
            self.note = QtWidgets.QLabel()
            self.note.setWordWrap(True)
            self.note.setStyleSheet("color: palette(mid);")
            v.addWidget(self.note)
            self.progress = QtWidgets.QProgressBar()
            self.progress.setVisible(False)
            v.addWidget(self.progress)
            self.auto_cb = QtWidgets.QCheckBox("Check for updates automatically when the app starts")
            self.auto_cb.setChecked(settings.value("auto_update", True, type=bool))
            self.auto_cb.toggled.connect(lambda on: settings.setValue("auto_update", on))
            v.addWidget(self.auto_cb)

            h = QtWidgets.QHBoxLayout()
            self.check_btn = QtWidgets.QPushButton("⟳ Check now")
            self.check_btn.clicked.connect(self.check)
            self.page_btn = QtWidgets.QPushButton("Release page")
            self.page_btn.clicked.connect(self._open_page)
            self.skip_btn = QtWidgets.QPushButton("Skip this version")
            self.skip_btn.setToolTip("Don't remind me about this version at startup")
            self.skip_btn.clicked.connect(self._skip)
            self.update_btn = QtWidgets.QPushButton("⬇ Update now")
            self.update_btn.setObjectName("apply")
            self.update_btn.clicked.connect(self._update)
            self.close_btn = QtWidgets.QPushButton("Close")
            self.close_btn.clicked.connect(self.reject)
            for b in (self.check_btn, self.page_btn, self.skip_btn):
                h.addWidget(b)
            h.addStretch(1)
            h.addWidget(self.update_btn)
            h.addWidget(self.close_btn)
            v.addLayout(h)

            if rel is not None:
                self.show_release(rel)
            else:
                self.check()

        def check(self):
            if self.check_worker or self.dl_worker:
                return
            self.rel = None
            self.head.setText(f"<b>You have version {VERSION}.</b><br>Checking GitHub for a newer release…")
            self.notes.clear()
            self.notes.setVisible(False)
            self.note.setText("")
            self._buttons()
            self.check_worker = UpdateCheckWorker()
            self.check_worker.result.connect(self._checked)
            self.check_worker.start()

        def _checked(self, res):
            self.check_worker.wait()
            self.check_worker = None
            self.settings.setValue("last_update_check", QtCore.QDateTime.currentDateTime())
            if isinstance(res, str):
                self.head.setText(f"<b>You have version {VERSION}.</b><br>"
                                  f"<span style='color:{RED}'>Couldn't check for updates: {res}</span>")
                self._buttons()
                return
            self.main.set_update_available(res if is_newer(res.version) else None)
            self.show_release(res)

        def show_release(self, rel):
            self.rel = rel
            newer = is_newer(rel.version)
            if newer:
                self.head.setText(f"<b>Version {rel.version} is available.</b> You have {VERSION}.")
            else:
                self.head.setText(f"<b>You're up to date</b> (version {VERSION}).")
            self.notes.setVisible(newer and bool(rel.notes.strip()))
            self.notes.setMarkdown(f"### {rel.name}\n\n{rel.notes}")
            target, reason = update_install_target()
            if newer and not rel.asset_url:
                self.note.setText("This release has no download for your system. "
                                  "Use <b>Release page</b> to get it.")
            elif newer and target is None:
                self.note.setText(reason + ("" if not IS_FROZEN else " Use <b>Release page</b> to download it."))
            elif newer:
                self.note.setText("Update now downloads it, closes the app, swaps in the new version "
                                  "and reopens it. Your settings are kept.")
            else:
                self.note.setText("")
            self._buttons()

        def _can_install(self):
            return (self.rel is not None and is_newer(self.rel.version) and bool(self.rel.asset_url)
                    and update_install_target()[0] is not None)

        def _buttons(self):
            busy = bool(self.check_worker or self.dl_worker)
            newer = self.rel is not None and is_newer(self.rel.version)
            self.check_btn.setEnabled(not busy)
            self.page_btn.setVisible(newer)
            self.skip_btn.setVisible(newer)
            self.skip_btn.setEnabled(not busy and newer
                                     and self.settings.value("skip_version", "") != self.rel.version)
            self.update_btn.setVisible(self._can_install())
            self.update_btn.setEnabled(not busy)
            self.close_btn.setText("Cancel download" if self.dl_worker else "Close")

        def _open_page(self):
            QtGui.QDesktopServices.openUrl(QtCore.QUrl(self.rel.page_url if self.rel else RELEASES_PAGE))

        def _skip(self):
            self.settings.setValue("skip_version", self.rel.version)
            self.main.set_update_available(None)
            self.reject()

        def _update(self):
            if not self._can_install() or self.dl_worker:
                return
            self.stage = Path(tempfile.mkdtemp(prefix=f"{APP_ID}-update-"))
            self.progress.setRange(0, 0)
            self.progress.setVisible(True)
            self.note.setText(f"Downloading {self.rel.asset_name}…")
            self.dl_worker = UpdateDownloadWorker(self.rel, self.stage)
            self.dl_worker.progress.connect(self._dl_progress)
            self.dl_worker.result.connect(self._downloaded)
            self.dl_worker.start()
            self._buttons()

        def _dl_progress(self, done, total):
            if total:
                self.progress.setRange(0, 1000)
                self.progress.setValue(int(done * 1000 / total))
                self.progress.setFormat(f"{done / 1e6:.1f} / {total / 1e6:.1f} MB")

        def _downloaded(self, res):
            self.dl_worker.wait()
            self.dl_worker = None
            self.progress.setVisible(False)
            if isinstance(res, str):
                shutil.rmtree(self.stage, ignore_errors=True)
                self.note.setText(f"<span style='color:{RED}'>Update failed: {res}</span>"
                                  if res != "cancelled" else "Download cancelled.")
                self._buttons()
                return
            self.note.setText("Download complete.")
            self._buttons()
            box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Question, APP_NAME,
                                        f"Version {self.rel.version} is ready to install.\n\n"
                                        "The app will close, update and reopen.",
                                        QtWidgets.QMessageBox.Ok | QtWidgets.QMessageBox.Cancel, self)
            box.button(QtWidgets.QMessageBox.Ok).setText("Restart now")
            if box.exec() != QtWidgets.QMessageBox.Ok:
                shutil.rmtree(self.stage, ignore_errors=True)
                self.note.setText("Update postponed.")
                return
            target, reason = update_install_target()
            if target is None:
                shutil.rmtree(self.stage, ignore_errors=True)
                self.note.setText(reason)
                return
            self.accept()
            if not self.main.close():           # the user kept the app open (unsaved changes)
                shutil.rmtree(self.stage, ignore_errors=True)
                self.main.flash("Update postponed: the app wasn't closed.")
                return
            try:
                launch_installer(res, target, self.stage)
            except OSError as e:
                QtWidgets.QMessageBox.warning(None, APP_NAME, f"Couldn't start the updater:\n{e}")
            QtWidgets.QApplication.quit()

        def reject(self):
            if self.dl_worker:                  # "Cancel download"
                self.dl_worker.cancel_ev.set()
                return
            super().reject()

        def busy(self):
            return bool(self.check_worker or self.dl_worker)

        def shutdown(self):
            if self.dl_worker:
                self.dl_worker.cancel_ev.set()
            for w in (self.check_worker, self.dl_worker):
                if w:
                    w.wait(10000)

    # ── main window ────────────────────────────────────────────────────────
    class MainWindow(QtWidgets.QMainWindow):
        def __init__(self):
            super().__init__()
            self.settings = QtCore.QSettings(APP_ID, APP_ID)
            self.setWindowTitle(APP_NAME)
            self.resize(1400, 860)
            self.setAcceptDrops(True)
            self.root: Path | None = None
            self.rows: list[FileRow] = []
            self.probe_worker = None
            self.apply_worker = None
            self.font_pt = float(self.settings.value("font_pt", QtWidgets.QApplication.font().pointSizeF() or 10))
            self._apply_style()

            # track-setter toolbar (lives inside its tab)
            tb = QtWidgets.QToolBar("Track setter")
            tb.setToolButtonStyle(Qt.ToolButtonTextOnly)
            self.act_open = tb.addAction("📂 Open folder…", self.choose_folder)
            self.act_open.setShortcut(QtGui.QKeySequence.Open)
            self.act_rescan = tb.addAction("⟳ Rescan", self.rescan)
            self.act_rescan.setShortcut(QtGui.QKeySequence.Refresh)
            self.recursive_cb = QtWidgets.QCheckBox("Include subfolders")
            self.recursive_cb.setChecked(self.settings.value("recursive", False, type=bool))
            self.recursive_cb.toggled.connect(self._recursive_toggled)
            tb.addSeparator()
            tb.addWidget(self.recursive_cb)
            tb.addSeparator()
            tb.addAction("☑ Select all", lambda: self._select_all(True))
            tb.addAction("☐ Select none", lambda: self._select_all(False))

            # global actions — shown at the right of the tab bar
            corner = QtWidgets.QToolBar()
            corner.setToolButtonStyle(Qt.ToolButtonTextOnly)
            a = corner.addAction("A−", lambda: self._zoom(-1))
            a.setShortcut(QtGui.QKeySequence.ZoomOut)
            a.setToolTip("Smaller text (Ctrl −)")
            a = corner.addAction("A+", lambda: self._zoom(+1))
            a.setShortcuts([QtGui.QKeySequence.ZoomIn, QtGui.QKeySequence("Ctrl+=")])
            a.setToolTip("Larger text (Ctrl +)")
            self.act_deps = corner.addAction("🧰 Dependencies", self.show_deps)
            self.act_deps.setToolTip("Check, install or update ffmpeg and MKVToolNix")
            self.act_updates = corner.addAction("⬆ Updates", lambda: self.show_updates())
            self.act_updates.setToolTip(f"Version {VERSION} — check for a newer release")
            self.act_log = corner.addAction("📝 Log")
            self.act_log.setCheckable(True)

            # center: stacked (empty page / list)
            self.stack = QtWidgets.QStackedWidget()
            empty = QtWidgets.QLabel("📂  Open a folder (Ctrl+O) or drag one here\n\n"
                                     "Click a track to make it the default · untick a track to remove it")
            empty.setAlignment(Qt.AlignCenter)
            empty.setStyleSheet("color: palette(mid);")
            self.stack.addWidget(empty)

            self.list_host = QtWidgets.QWidget()
            self.list_layout = QtWidgets.QVBoxLayout(self.list_host)
            self.list_layout.setContentsMargins(8, 8, 8, 8)
            self.list_layout.setSpacing(8)
            self.list_layout.addStretch(1)
            scroll = QtWidgets.QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(self.list_host)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            self.scroll = scroll
            self.stack.addWidget(scroll)

            side = self._build_side_panel()
            split = QtWidgets.QSplitter(Qt.Horizontal)
            split.addWidget(self.stack)
            split.addWidget(side)
            split.setStretchFactor(0, 1)
            split.setStretchFactor(1, 0)
            split.setSizes([1060, 340])
            split.setChildrenCollapsible(False)

            # bottom bar
            bottom = QtWidgets.QWidget()
            bl = QtWidgets.QHBoxLayout(bottom)
            bl.setContentsMargins(10, 6, 10, 8)
            self.status_lbl = QtWidgets.QLabel("")
            self.progress = QtWidgets.QProgressBar()
            self.progress.setFixedWidth(300)
            self.progress.setVisible(False)
            self.cancel_btn = QtWidgets.QPushButton("Cancel")
            self.cancel_btn.setVisible(False)
            self.cancel_btn.clicked.connect(self._cancel_apply)
            self.apply_btn = QtWidgets.QPushButton("Apply changes")
            self.apply_btn.setObjectName("apply")
            self.apply_btn.setShortcut(QtGui.QKeySequence("Ctrl+Return"))
            self.apply_btn.setToolTip("Write all pending changes to the files (Ctrl+Enter)")
            self.apply_btn.clicked.connect(self.apply_changes)
            bl.addWidget(self.status_lbl, 1)
            bl.addWidget(self.progress)
            bl.addWidget(self.cancel_btn)
            bl.addWidget(self.apply_btn)

            track_page = QtWidgets.QWidget()
            cl = QtWidgets.QVBoxLayout(track_page)
            cl.setContentsMargins(0, 0, 0, 0)
            cl.setSpacing(0)
            cl.addWidget(tb)
            cl.addWidget(split, 1)
            cl.addWidget(bottom)

            self.music = MusicPage(self.settings, lambda m: self.log.appendPlainText(m))
            self.music.titleChanged.connect(self._update_title)
            self.tabs = QtWidgets.QTabWidget()
            self.tabs.setDocumentMode(True)
            self.tabs.addTab(track_page, "🎬 Track Setter")
            self.tabs.addTab(self.music, "🎵 Music Tags")
            self.tabs.setCornerWidget(corner, Qt.TopRightCorner)
            self.tabs.setCurrentIndex(min(1, max(0, int(self.settings.value("tab", 0)))))
            self.tabs.currentChanged.connect(self._tab_changed)
            self.setCentralWidget(self.tabs)

            # log dock
            self.log = QtWidgets.QPlainTextEdit()
            self.log.setReadOnly(True)
            dock = QtWidgets.QDockWidget("Log", self)
            dock.setWidget(self.log)
            dock.setObjectName("logdock")
            self.addDockWidget(Qt.BottomDockWidgetArea, dock)
            dock.setVisible(False)
            self.act_log.toggled.connect(dock.setVisible)
            dock.visibilityChanged.connect(self.act_log.setChecked)

            self._update_ui()
            self._update_title()

            self.update_dlg = None
            self.auto_worker = None
            if self.settings.value("auto_update", True, type=bool):
                QtCore.QTimer.singleShot(3000, self._auto_check)

        # ── side panel ─────────────────────────────────────────────────────
        def _build_side_panel(self):
            w = QtWidgets.QWidget()
            v = QtWidgets.QVBoxLayout(w)
            v.setContentsMargins(8, 8, 8, 8)
            self.scope_lbl = QtWidgets.QLabel()
            self.scope_lbl.setWordWrap(True)
            v.addWidget(self.scope_lbl)

            # default by language
            g1 = QtWidgets.QGroupBox("Set default by language")
            f1 = QtWidgets.QFormLayout(g1)
            self.def_audio = QtWidgets.QComboBox()
            self.def_sub = QtWidgets.QComboBox()
            self.def_pref = QtWidgets.QComboBox()
            self.def_pref.addItem("Full subtitles", "full")
            self.def_pref.addItem("Forced only", "forced")
            self.def_pref.addItem("SDH", "sdh")
            self.def_pref.setToolTip("When a file has several subtitle tracks in that language, prefer this kind")
            f1.addRow("Audio:", self.def_audio)
            f1.addRow("Subtitle:", self.def_sub)
            f1.addRow("Prefer:", self.def_pref)
            b = QtWidgets.QPushButton("Set defaults")
            b.clicked.connect(self.bulk_set_defaults)
            f1.addRow(b)
            v.addWidget(g1)

            # keep languages
            g2 = QtWidgets.QGroupBox("Keep only these languages")
            l2 = QtWidgets.QVBoxLayout(g2)
            hint = QtWidgets.QLabel("Untick languages to remove those tracks.")
            hint.setWordWrap(True)
            l2.addWidget(hint)
            l2.addWidget(QtWidgets.QLabel("🔊 Audio"))
            self.keep_audio = QtWidgets.QListWidget()
            l2.addWidget(self.keep_audio, 1)
            l2.addWidget(QtWidgets.QLabel("💬 Subtitles"))
            self.keep_sub = QtWidgets.QListWidget()
            l2.addWidget(self.keep_sub, 1)
            h = QtWidgets.QHBoxLayout()
            b1 = QtWidgets.QPushButton("Apply filter")
            b1.setToolTip("Mark tracks in unticked languages for removal.\n"
                          "A file whose audio is entirely in unticked languages keeps its audio.")
            b1.clicked.connect(self.bulk_filter)
            b2 = QtWidgets.QPushButton("Tick all")
            b2.clicked.connect(self._tick_all_langs)
            h.addWidget(b1)
            h.addWidget(b2)
            l2.addLayout(h)
            v.addWidget(g2, 1)

            b3 = QtWidgets.QPushButton("↺ Reset all pending changes")
            b3.clicked.connect(self.reset_all)
            v.addWidget(b3)
            w.setMinimumWidth(300)
            return w

        def _populate_side_lists(self):
            counts = {"audio": {}, "subtitle": {}}
            for r in self.rows:
                for kind in counts:
                    for lang in {t.lang for t in r.mf.tracks(kind)}:
                        counts[kind][lang] = counts[kind].get(lang, 0) + 1
            for combo, kind, extra in ((self.def_audio, "audio", []),
                                       (self.def_sub, "subtitle", [("None (no default subtitle)", "__none__")])):
                prev = combo.currentData()
                combo.clear()
                combo.addItem("— don't change —", None)
                for label, data in extra:
                    combo.addItem(label, data)
                for lang, n in sorted(counts[kind].items(), key=lambda x: (-x[1], x[0])):
                    combo.addItem(f"{lang_label(lang)} — {n} file{'s' if n != 1 else ''}", lang)
                i = combo.findData(prev)
                combo.setCurrentIndex(max(0, i))
            for lw, kind in ((self.keep_audio, "audio"), (self.keep_sub, "subtitle")):
                lw.clear()
                for lang, n in sorted(counts[kind].items(), key=lambda x: (-x[1], x[0])):
                    extra = "  ⚠ untagged" if lang == "und" else ""
                    it = QtWidgets.QListWidgetItem(f"{lang_label(lang)} — {n} file{'s' if n != 1 else ''}{extra}")
                    it.setData(Qt.UserRole, lang)
                    it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
                    it.setCheckState(Qt.Checked)
                    lw.addItem(it)

        def _tick_all_langs(self):
            for lw in (self.keep_audio, self.keep_sub):
                for i in range(lw.count()):
                    lw.item(i).setCheckState(Qt.Checked)

        # ── scope ──────────────────────────────────────────────────────────
        def _valid_rows(self):
            return [r for r in self.rows if not r.mf.error]

        def scope_rows(self, exclude=None):
            sel = [r for r in self._valid_rows() if r.sel.isChecked() and r is not exclude]
            if sel:
                return sel
            return [r for r in self._valid_rows() if r is not exclude]

        def _select_all(self, v):
            for r in self.rows:
                r.sel.setChecked(v)

        # ── folder handling ────────────────────────────────────────────────
        def choose_folder(self):
            start = str(self.root or self.settings.value("last_folder", str(Path.home())))
            d = QtWidgets.QFileDialog.getExistingDirectory(self, "Choose a folder with videos", start)
            if d:
                self.open_folder(Path(d))

        def _recursive_toggled(self, v):
            self.settings.setValue("recursive", v)
            if self.root:
                self.rescan()

        def _confirm_discard(self) -> bool:
            n = sum(r.mf.is_dirty() for r in self.rows)
            if not n:
                return True
            return QtWidgets.QMessageBox.question(
                self, APP_NAME, f"Discard pending changes for {n} file(s)?",
                QtWidgets.QMessageBox.Discard | QtWidgets.QMessageBox.Cancel
            ) == QtWidgets.QMessageBox.Discard

        def open_folder(self, path: Path):
            if self._busy() or not self._confirm_discard():
                return
            self.root = path
            self.settings.setValue("last_folder", str(path))
            self._update_title()
            self._start_probe()

        def rescan(self):
            if self.root:
                if self._busy() or not self._confirm_discard():
                    return
                self._start_probe()

        def _start_probe(self):
            self._clear_rows()
            self.progress.setVisible(True)
            self.progress.setRange(0, 0)
            self.status_lbl.setText("Scanning…")
            self.probe_worker = ProbeWorker(self.root, self.recursive_cb.isChecked())
            self.probe_worker.progress.connect(self._probe_progress)
            self.probe_worker.finishedProbe.connect(self._probe_done)
            self._update_ui()
            self.probe_worker.start()

        def _probe_progress(self, done, total):
            self.progress.setRange(0, max(total, 1))
            self.progress.setValue(done)
            self.status_lbl.setText(f"Reading tracks… {done} / {total}")

        def _probe_done(self, results):
            self.progress.setVisible(False)
            self.probe_worker = None
            if results and isinstance(results[0], str):
                QtWidgets.QMessageBox.warning(self, APP_NAME, f"Could not read folder:\n{results[0]}")
                results = []
            self.list_host.setUpdatesEnabled(False)
            for mf in results:
                row = FileRow(mf)
                row.changed.connect(self._update_ui)
                row.templateRequested.connect(self.apply_template)
                row.message.connect(self._flash)
                self.list_layout.insertWidget(self.list_layout.count() - 1, row)
                self.rows.append(row)
            self.list_host.setUpdatesEnabled(True)
            self.stack.setCurrentIndex(1 if self.rows else 0)
            self._populate_side_lists()
            errs = sum(1 for r in self.rows if r.mf.error)
            msg = f"Found {len(self.rows)} video file(s)" + (f", {errs} unreadable" if errs else "")
            if not self.rows:
                msg = "No video files found (.mkv .mp4 .m4v .mov)"
            self._flash(msg)
            self._update_ui()

        def _clear_rows(self):
            for r in self.rows:
                r.setParent(None)
                r.deleteLater()
            self.rows = []
            self.stack.setCurrentIndex(0)

        # ── bulk actions ───────────────────────────────────────────────────
        def _after_bulk(self, rows, what, notes_count):
            for r in rows:
                r.refresh()
            self._update_ui()
            extra = f" · {notes_count} file(s) need attention (see ⚠ notes)" if notes_count else ""
            self._flash(f"{what} on {len(rows)} file(s){extra}")

        def apply_template(self, src_row):
            targets = self.scope_rows(exclude=src_row)
            if not targets:
                return
            n = sum(1 for r in targets if copy_choices(src_row.mf, r.mf))
            self._after_bulk(targets, f"Copied choices from “{src_row.mf.path.name}”", n)

        def bulk_set_defaults(self):
            a, s = self.def_audio.currentData(), self.def_sub.currentData()
            if not a and not s:
                self._flash("Pick an audio and/or subtitle language first.")
                return
            rows = self.scope_rows()
            pref = self.def_pref.currentData()
            n = sum(1 for r in rows if set_default_by_lang(r.mf, a, s, pref))
            self._after_bulk(rows, "Set defaults", n)

        def bulk_filter(self):
            def checked(lw):
                return {lw.item(i).data(Qt.UserRole) for i in range(lw.count())
                        if lw.item(i).checkState() == Qt.Checked}
            a, s = checked(self.keep_audio), checked(self.keep_sub)
            all_a = {self.keep_audio.item(i).data(Qt.UserRole) for i in range(self.keep_audio.count())}
            all_s = {self.keep_sub.item(i).data(Qt.UserRole) for i in range(self.keep_sub.count())}
            if a == all_a and s == all_s:
                self._flash("All languages are ticked — untick the ones you want removed.")
                return
            rows = self.scope_rows()
            n = sum(1 for r in rows if filter_languages(r.mf, a if a != all_a else None,
                                                        s if s != all_s else None))
            self._after_bulk(rows, "Language filter applied", n)

        def reset_all(self):
            for r in self.rows:
                if not r.mf.error:
                    r.mf.reset()
                r.status = ""
                r.refresh()
            self._update_ui()

        # ── apply ──────────────────────────────────────────────────────────
        def apply_changes(self):
            dirty = [r for r in self.rows if r.mf.is_dirty()]
            if not dirty or self._busy():
                return
            remux = [r for r in dirty if r.mf.has_removals() or not r.mf.is_mkv]
            quick = len(dirty) - len(remux)
            removing = sum(r.mf.has_removals() for r in dirty)
            text = (f"{len(dirty)} file(s) will be modified in place.\n\n"
                    f"• {quick} quick in-place flag edit(s) (MKV)\n"
                    f"• {len(remux)} full rewrite(s) — stream copy, no re-encode"
                    + (f"\n   ({removing} with tracks removed)" if removing else "")
                    + "\n\nRemoved tracks can't be recovered. Continue?")
            box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Question, APP_NAME, text,
                                        QtWidgets.QMessageBox.Ok | QtWidgets.QMessageBox.Cancel, self)
            box.button(QtWidgets.QMessageBox.Ok).setText("Apply")
            box.setDetailedText("\n".join(f"{r.mf.rel}\n    {r.mf.summary()}" for r in dirty))
            if box.exec() != QtWidgets.QMessageBox.Ok:
                return
            self.log.appendPlainText(f"── Applying {len(dirty)} file(s) ──")
            self.apply_worker = ApplyWorker([(r, r.mf) for r in dirty])
            self.apply_worker.progress.connect(self._apply_progress)
            self.apply_worker.fileDone.connect(self._apply_file_done)
            self.apply_worker.logLine.connect(self.log.appendPlainText)
            self.apply_worker.finished.connect(self._apply_finished)
            self._ok = self._fail = 0
            self.progress.setRange(0, len(dirty) * 100)
            self.progress.setValue(0)
            self.progress.setVisible(True)
            self.cancel_btn.setVisible(True)
            self.cancel_btn.setEnabled(True)
            self._update_ui()
            self.apply_worker.start()

        def _apply_progress(self, k, total, pct, name):
            self.progress.setValue(k * 100 + pct)
            if name:
                self.status_lbl.setText(f"Applying {k + 1} / {total}: {name}  ({pct}%)")

        def _apply_file_done(self, row, ok, msg, new_mf):
            if ok:
                self._ok += 1
                row.set_media(new_mf, "ok", msg)
            else:
                self._fail += 1
                row.set_result("fail", msg)
            self.scroll.ensureWidgetVisible(row, 0, 40)

        def _apply_finished(self):
            self.apply_worker = None
            self.progress.setVisible(False)
            self.cancel_btn.setVisible(False)
            self._populate_side_lists()
            self._update_ui()
            msg = f"Done: {self._ok} updated" + (f", {self._fail} failed" if self._fail else "")
            self.log.appendPlainText(msg)
            self._flash(msg)
            if self._fail:
                self.act_log.setChecked(True)

        def _cancel_apply(self):
            if self.apply_worker:
                self.cancel_btn.setEnabled(False)
                self.status_lbl.setText("Cancelling…")
                self.apply_worker.cancel()

        # ── updates ────────────────────────────────────────────────────────
        def _auto_check(self):
            if self.auto_worker or (self.update_dlg and self.update_dlg.isVisible()):
                return
            self.auto_worker = UpdateCheckWorker()
            self.auto_worker.result.connect(self._auto_checked)
            self.auto_worker.start()

        def _auto_checked(self, res):
            self.auto_worker.wait()
            self.auto_worker = None
            if isinstance(res, str):
                self.log.appendPlainText(f"Update check failed: {res}")
                return
            self.settings.setValue("last_update_check", QtCore.QDateTime.currentDateTime())
            if not is_newer(res.version):
                self.log.appendPlainText(f"Up to date (version {VERSION}).")
                return
            self.set_update_available(res)
            self.log.appendPlainText(f"Version {res.version} is available (you have {VERSION}).")
            if self.settings.value("skip_version", "") != res.version:
                self.show_updates(res)

        def set_update_available(self, rel):
            if rel:
                self.act_updates.setText(f"⬆ Update to {rel.version}")
                self.act_updates.setToolTip(f"Version {rel.version} is available — you have {VERSION}")
            else:
                self.act_updates.setText("⬆ Updates")
                self.act_updates.setToolTip(f"Version {VERSION} — check for a newer release")

        def show_updates(self, rel=None):
            dlg = self.update_dlg
            if dlg and dlg.isVisible():
                dlg.raise_()
                dlg.activateWindow()
                return
            if dlg and dlg.busy():
                return
            self.update_dlg = UpdateDialog(self, self.settings, rel)
            self.update_dlg.show()

        def flash(self, msg):
            self._flash(msg)

        # ── misc ───────────────────────────────────────────────────────────
        def _tab_changed(self, i):
            self.settings.setValue("tab", i)
            self._update_title()

        def _update_title(self):
            root = self.music.root if self.tabs.currentWidget() is self.music else self.root
            self.setWindowTitle(f"{APP_NAME} — {root}" if root else APP_NAME)

        def show_deps(self):
            if self._busy():
                return
            DepsDialog(self).exec()
            missing = detect_tools()
            if missing:
                self._flash("Missing tools: " + ", ".join(missing) + " — some files can't be read or changed.")

        def _busy(self):
            return bool(self.probe_worker or self.apply_worker)

        def _update_ui(self):
            busy = self._busy()
            n = sum(r.mf.is_dirty() for r in self.rows)
            self.apply_btn.setText(f"Apply changes ({n})" if n else "Apply changes")
            self.apply_btn.setEnabled(bool(n) and not busy)
            self.list_host.setEnabled(not busy)
            for a in (self.act_open, self.act_rescan, self.act_deps):
                a.setEnabled(not busy)
            self.act_rescan.setEnabled(not busy and self.root is not None)
            self.recursive_cb.setEnabled(not busy)
            sel = sum(1 for r in self._valid_rows() if r.sel.isChecked())
            total = len(self._valid_rows())
            if sel:
                self.scope_lbl.setText(f"Bulk actions affect <b>{sel} selected</b> file(s).")
            else:
                self.scope_lbl.setText(f"Bulk actions affect <b>all {total}</b> file(s).<br>"
                                       "<span style='color:gray'>Tick files on the left to limit them.</span>")

        def _flash(self, msg):
            self.status_lbl.setText(msg)
            self.log.appendPlainText(msg)

        def _zoom(self, d):
            self.font_pt = max(7.0, min(24.0, self.font_pt + d))
            self.settings.setValue("font_pt", self.font_pt)
            self._apply_style()

        def _apply_style(self):
            QtWidgets.QApplication.instance().setStyleSheet(stylesheet(self.font_pt))

        def dragEnterEvent(self, e):
            if e.mimeData().hasUrls():
                e.acceptProposedAction()

        def dropEvent(self, e):
            if self.tabs.currentWidget() is self.music:
                self.music.open_paths([Path(u.toLocalFile()) for u in e.mimeData().urls()])
                return
            for u in e.mimeData().urls():
                p = Path(u.toLocalFile())
                if p.is_dir():
                    self.open_folder(p)
                    return
                if p.is_file():
                    self.open_folder(p.parent)
                    return

        def closeEvent(self, e):
            if self.music.save_worker:
                QtWidgets.QMessageBox.information(self, APP_NAME, "Tags are being saved — please wait.")
                e.ignore()
                return
            if self.music.dirty_count() and QtWidgets.QMessageBox.question(
                    self, APP_NAME, f"You have unsaved tag changes for {self.music.dirty_count()} "
                    "music file(s). Quit anyway?") != QtWidgets.QMessageBox.Yes:
                e.ignore()
                return
            if self.apply_worker:
                if QtWidgets.QMessageBox.question(
                        self, APP_NAME, "Changes are being applied. Cancel and quit?\n"
                        "(The file currently being rewritten will be left untouched.)"
                ) != QtWidgets.QMessageBox.Yes:
                    e.ignore()
                    return
                self.apply_worker.cancel()
                self.apply_worker.wait(15000)
            elif any(r.mf.is_dirty() for r in self.rows):
                if QtWidgets.QMessageBox.question(
                        self, APP_NAME, "You have unapplied changes. Quit anyway?"
                ) != QtWidgets.QMessageBox.Yes:
                    e.ignore()
                    return
            if self.probe_worker:
                self.probe_worker.wait(5000)
            self.music.wait_idle()
            self.music.save_state()
            if self.update_dlg:
                self.update_dlg.shutdown()
            if self.auto_worker:
                self.auto_worker.wait(10000)
            e.accept()

    # ── startup ────────────────────────────────────────────────────────────
    QtWidgets.QApplication.setApplicationName(APP_NAME)
    QtWidgets.QApplication.setOrganizationName(APP_ID)
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    app.setStyle("Fusion")

    app.setStyleSheet(stylesheet(float(QtCore.QSettings(APP_ID, APP_ID).value(
        "font_pt", app.font().pointSizeF() or 10))))
    if detect_tools():
        if DepsDialog(startup=True).exec() != QtWidgets.QDialog.Accepted:
            return 1

    win = MainWindow()
    win.show()
    if start_folder and Path(start_folder).is_dir():
        def open_start():
            if win.tabs.currentWidget() is win.music:
                win.music.open_folder(Path(start_folder).resolve())
            else:
                win.open_folder(Path(start_folder).resolve())
        QtCore.QTimer.singleShot(0, open_start)
    return app.exec()


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else None
    if "--version" in sys.argv:
        print(f"{APP_NAME} {VERSION}")
        return 0
    if "--check-update" in sys.argv:
        try:
            rel = fetch_latest_release()
        except RuntimeError as e:
            print(f"Update check failed: {e}")
            return 1
        state = "newer" if is_newer(rel.version) else "not newer"
        print(f"Installed {VERSION}; latest release {rel.version} ({state}); "
              f"download for this system: {rel.asset_name or 'none'}")
        return 0
    return run_gui(arg)


if __name__ == "__main__":
    sys.exit(main())
