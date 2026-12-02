#!/usr/bin/env python3
"""Optimize a generated grub.cfg for aura-grub's minimalist icon-first menu.

Why this exists:
  GRUB2's gfxmenu always allocates a selectable slot for every top-level
  menuentry and submenu in grub.cfg. Because aura-grub hides unselected text
  labels (item_color = "#00000000"), entries without a matching icon (such as
  "Advanced options for ..." submenus or "UEFI Firmware Settings") appear as
  invisible blank slots that require extra Up/Down keypresses to skip past.
  Additionally, raw os-prober / 10_linux titles (like "Windows Boot Manager
  (on /dev/nvme0n1p1)" or "Fedora Linux (6.11.5-300.fc41.x86_64) 41
  (Workstation Edition)") are verbose and clutter the minimalist menu.

What this script does:
  1. Removes top-level `submenu` blocks (e.g., "Advanced options for ...").
  2. Keeps only the main (first) boot entry in `10_linux` / `20_linux_xen`
     (pruning older kernels, rescue, recovery, fallback, and debug entries).
  3. Keeps only the main boot entry per OS in `30_os-prober` (pruning
     recovery/rescue/fallback and duplicate kernel entries for the same OS).
  4. Prunes `20_memtest86+` entries.
  5. In `30_uefi-firmware`: removes the duplicate entry when `--drop-uefi` is
     set (e.g., when aura-grub's `--power-buttons` already adds UEFI Firmware),
     or injects `--class efi` so it renders with an icon instead of a blank row.
  6. Normalizes verbose OS titles to clean labels (e.g., "Windows 11",
     "Fedora 41", "Ubuntu 24.04 LTS", "Arch Linux", "Debian 12", "macOS",
     "UEFI Firmware") without altering any boot commands or entry IDs.
  7. Ensures every remaining top-level `menuentry` has a matching `--class`
     (including distro-specific classes for `30_os-prober` Linux entries) so
     every entry renders with the right icon and never as a blank slot.
  8. Validates syntax with `grub2-script-check` / `grub-script-check` before
     atomically replacing the target file.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable


SECTION_BEGIN_RE = re.compile(r"^### BEGIN\s+(.+?)\s+###\s*$")
SECTION_END_RE = re.compile(r"^### END\s+(.+?)\s+###\s*$")
ENTRY_START_RE = re.compile(r"^([ \t]*)(menuentry|submenu)\s+(.*)$")
CLASS_RE = re.compile(r"--class\s+(['\"]?)([A-Za-z0-9_.-]+)\1")
DEVICE_RE = re.compile(r"\s*\(on\s+([^)]+)\)\s*$", re.IGNORECASE)
CHAINLOADER_RE = re.compile(r"^\s*chainloader\s+([^\s#]+)", re.IGNORECASE)
IF_OPEN_RE = re.compile(r"^\s*if\b")
FI_CLOSE_RE = re.compile(r"^\s*fi\b")

# Secondary / non-main boot entries that should never be chosen as the main boot entry
NON_MAIN_TITLE_RE = re.compile(
    r"\b("
    r"recovery|"
    r"rescue|"
    r"failsafe|"
    r"fallback|"
    r"single[\s-]?user|"
    r"safe\s*mode|"
    r"emergency|"
    r"memtest86\+?|"
    r"memory\s+test"
    r")\b|0-rescue|\+debug\b|\(debug\)",
    re.IGNORECASE,
)

# Icon classes that already map to specific aura-grub icons
SPECIFIC_ICON_CLASSES = frozenset(
    {
        "arch",
        "debian",
        "efi",
        "fedora",
        "macos",
        "macosx",
        "restart",
        "shutdown",
        "ubuntu",
        "windows",
    }
)

# All icon classes that have a matching PNG in themes/*/icons/
AVAILABLE_ICON_CLASSES = SPECIFIC_ICON_CLASSES | frozenset({"linux", "gnu-linux", "recovery"})

DEFAULT_ESP_MOUNT_POINTS = (
    Path("/boot/efi"),
    Path("/efi"),
    Path("/boot"),
)


def scan_brace_delta(line: str, in_single: bool, in_double: bool) -> tuple[int, bool, bool]:
    """Compute net `{` - `}` block brace delta for a GRUB2 script line.

    Respects single quotes, double quotes (with backslash escapes), `#` comments
    outside quotes, and `${var}` parameter expansions.
    """
    delta = 0
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue

        # Outside quotes
        if ch == "#":
            break
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "$" and i + 1 < n and line[i + 1] == "{":
            # Skip ${...} variable expansion so its braces aren't treated as blocks
            end = line.find("}", i + 2)
            if end != -1:
                i = end + 1
                continue
        if ch == "{":
            delta += 1
        elif ch == "}":
            delta -= 1
        i += 1
    return delta, in_single, in_double


def find_title_token(header_line: str) -> tuple[int, int, str] | None:
    """Locate the title token in a menuentry/submenu header line.

    Returns (start_idx, end_idx, unquoted_title) where header_line[start_idx:end_idx]
    is the exact raw token (including quotes, if any).
    """
    m = re.match(r"^[ \t]*(?:menuentry|submenu)[ \t]+", header_line)
    if not m:
        return None
    start = m.end()
    n = len(header_line)
    if start >= n:
        return None

    quote = header_line[start]
    if quote == "'":
        end = header_line.find("'", start + 1)
        if end == -1:
            return start, n, header_line[start + 1 :]
        return start, end + 1, header_line[start + 1 : end]

    if quote == '"':
        out: list[str] = []
        i = start + 1
        while i < n:
            if header_line[i] == "\\" and i + 1 < n:
                out.append(header_line[i + 1])
                i += 2
                continue
            if header_line[i] == '"':
                return start, i + 1, "".join(out)
            out.append(header_line[i])
            i += 1
        return start, n, "".join(out)

    # Unquoted single-word title
    i = start
    while i < n and not header_line[i].isspace():
        i += 1
    return start, i, header_line[start:i]


def extract_title(header_line: str) -> str:
    """Extract the unquoted title from a menuentry/submenu header line."""
    tok = find_title_token(header_line)
    return tok[2] if tok else ""


def format_grub_quoted(text: str) -> str:
    """Format a title safely as a GRUB2 quoted string."""
    if "'" not in text:
        return f"'{text}'"
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
    return f'"{escaped}"'


def replace_title(header_line: str, new_title: str) -> str:
    """Replace only the title token on a menuentry header line, preserving all flags and IDs."""
    tok = find_title_token(header_line)
    if not tok:
        return header_line
    start, end, old_title = tok
    if new_title == old_title or not new_title:
        return header_line
    return f"{header_line[:start]}{format_grub_quoted(new_title)}{header_line[end:]}"


def _find_case_insensitive_path(base: Path, rel_path: str) -> Path | None:
    """Resolve a FAT32-style relative path case-insensitively under base."""
    parts = [p for p in rel_path.lstrip("/").split("/") if p]
    cur = base
    try:
        if not cur.is_dir():
            return None
        for part in parts:
            target = part.lower()
            matched: Path | None = None
            for child in cur.iterdir():
                if child.name.lower() == target:
                    matched = child
                    break
            if matched is None:
                return None
            cur = matched
        return cur if cur.is_file() else None
    except OSError:
        return None


def parse_pe_file_version(data: bytes) -> tuple[int, int, int, int] | None:
    """Extract (major, minor, build, revision) from a PE binary's VS_FIXEDFILEINFO."""
    # VS_FIXEDFILEINFO magic 0xFEEF04BD (LE) followed by dwStrucVersion 0x00010000 (LE)
    sig = b"\xbd\x04\xef\xfe\x00\x00\x01\x00"
    idx = data.find(sig)
    if idx == -1 or idx + 16 > len(data):
        return None
    ms, ls = struct.unpack_from("<II", data, idx + 8)
    major = (ms >> 16) & 0xFFFF
    minor = ms & 0xFFFF
    build = (ls >> 16) & 0xFFFF
    revision = ls & 0xFFFF
    return major, minor, build, revision


def detect_windows_version(
    block_lines: list[str],
    esp_roots: Iterable[Path] = DEFAULT_ESP_MOUNT_POINTS,
) -> str:
    """Detect Windows version label (e.g. 'Windows 11') from bootmgfw.efi if accessible.

    Falls back to 'Windows' when the EFI binary is not mounted or readable.
    """
    efi_rel_paths: list[str] = []
    for bline in block_lines[1:]:
        m = CHAINLOADER_RE.match(bline)
        if m:
            efi_rel_paths.append(m.group(1).strip("'\""))
    if not efi_rel_paths:
        efi_rel_paths.append("/EFI/Microsoft/Boot/bootmgfw.efi")

    for root in esp_roots:
        for rel in efi_rel_paths:
            efi_path = _find_case_insensitive_path(root, rel)
            if efi_path is None:
                continue
            try:
                data = efi_path.read_bytes()
            except OSError:
                continue
            ver = parse_pe_file_version(data)
            if not ver:
                continue
            major, minor, build, _ = ver
            if major == 10 and minor == 0:
                if build >= 22000:
                    return "Windows 11"
                if build >= 10240:
                    return "Windows 10"
            elif major == 6:
                if minor == 3:
                    return "Windows 8.1"
                if minor == 2:
                    return "Windows 8"
                if minor == 1:
                    return "Windows 7"
                if minor == 0:
                    return "Windows Vista"
    return "Windows"


def clean_entry_title(
    title: str,
    section: str,
    block_lines: list[str],
    esp_roots: Iterable[Path] = DEFAULT_ESP_MOUNT_POINTS,
) -> str:
    """Normalize verbose GRUB2 / os-prober titles into clean, concise OS labels."""
    if section == "40_custom":
        return title

    t = title.strip()
    if not t:
        return title

    # UEFI Firmware Settings -> UEFI Firmware
    if section == "30_uefi-firmware" or re.fullmatch(
        r"uefi\s+firmware\s+settings", t, re.IGNORECASE
    ):
        return "UEFI Firmware"

    # Strip trailing device suffix: "(on /dev/nvme0n1p1)" or "(on hd0,gpt1)"
    t = DEVICE_RE.sub("", t).strip()

    # Strip "(loader)" suffix used by legacy os-prober
    t = re.sub(r"\s*\(loader\)\s*$", "", t, flags=re.IGNORECASE).strip()

    # Strip ", with Linux ..." / ", with Xen ..."
    t = re.sub(r",\s*with\s+(?:Linux|Xen)\b.*$", "", t, flags=re.IGNORECASE).strip()

    low = t.lower()

    # Windows
    if "windows" in low:
        m_win = re.search(
            r"\bwindows\s+(11|10|8\.1|8|7|vista|xp|server\s+\d{4})\b",
            t,
            re.IGNORECASE,
        )
        if m_win:
            ver_str = m_win.group(1)
            if ver_str.lower() == "vista":
                return "Windows Vista"
            if ver_str.lower() == "xp":
                return "Windows XP"
            if ver_str.lower().startswith("server"):
                return f"Windows {ver_str.title()}"
            return f"Windows {ver_str}"
        # "Windows Boot Manager" or generic "Windows"
        return detect_windows_version(block_lines, esp_roots=esp_roots)

    # macOS / Mac OS X
    if re.search(r"\b(macos|mac\s*os\s*x?)\b", low):
        return "macOS"

    # Strip parenthesized kernel version, e.g. "(6.11.5-300.fc41.x86_64)" or "(5.15.0-91-generic)"
    t = re.sub(r"\s*\(\d+\.\d+\.\d+[^)]*\)", "", t).strip()
    low = t.lower()

    # Fedora: "Fedora Linux 41 (Workstation Edition)" -> "Fedora 41"
    m_fed = re.match(
        r"^fedora(?:\s+linux)?(?:\s+(\d+))?(?:\s+\([^)]*\))?$",
        t,
        re.IGNORECASE,
    )
    if m_fed:
        return f"Fedora {m_fed.group(1)}" if m_fed.group(1) else "Fedora Linux"

    # Ubuntu & flavors: "Ubuntu 24.04.1 LTS (24.04)" -> "Ubuntu 24.04 LTS"
    m_ubu = re.match(
        r"^((?:k|x|l|ed)?ubuntu(?:\s+studio|\s+mate|\s+budgie|\s+cinnamon)?)"
        r"(?:\s+(\d+\.\d+)(?:\.\d+)?(\s+LTS)?)?"
        r"(?:\s+\([^)]*\))?$",
        t,
        re.IGNORECASE,
    )
    if m_ubu:
        name = m_ubu.group(1)
        ver = m_ubu.group(2)
        lts = " LTS" if m_ubu.group(3) else ""
        return f"{name} {ver}{lts}" if ver else name

    # Debian: "Debian GNU/Linux 12 (bookworm)" -> "Debian 12", "Debian GNU/Linux" -> "Debian"
    m_deb = re.match(
        r"^debian(?:\s+gnu/linux)?(?:\s+(\d+(?:\.\d+)?))?(?:\s+.*)?$",
        t,
        re.IGNORECASE,
    )
    if m_deb:
        return f"Debian {m_deb.group(1)}" if m_deb.group(1) else "Debian"

    # Kali: "Kali GNU/Linux Rolling" -> "Kali Linux"
    if re.match(r"^kali(?:\s+gnu/linux|\s+linux)?\b", low):
        return "Kali Linux"

    # Arch & Arch-based
    if re.match(r"^arch\s+linux\b", low):
        return "Arch Linux"
    if re.match(r"^manjaro\b", low):
        return "Manjaro Linux"
    if re.match(r"^endeavouros\b", low):
        return "EndeavourOS"
    if re.match(r"^cachyos\b", low):
        return "CachyOS"
    if re.match(r"^garuda\b", low):
        return "Garuda Linux"

    # Linux Mint: "Linux Mint 22 Wilma (22)" -> "Linux Mint 22"
    m_mint = re.match(r"^linux\s+mint(?:\s+(\d+(?:\.\d+)?))?", t, re.IGNORECASE)
    if m_mint:
        return f"Linux Mint {m_mint.group(1)}" if m_mint.group(1) else "Linux Mint"

    # Pop!_OS: "Pop!_OS 22.04 LTS (22.04)" -> "Pop!_OS 22.04 LTS"
    m_pop = re.match(r"^pop!_os(?:\s+(\d+\.\d+(?:\s+LTS)?))?", t, re.IGNORECASE)
    if m_pop:
        return f"Pop!_OS {m_pop.group(1)}" if m_pop.group(1) else "Pop!_OS"

    # RHEL / Rocky / Alma / CentOS / Nobara / Bazzite: strip trailing codename/edition parens
    m_el = re.match(
        r"^(Red Hat Enterprise Linux|Rocky Linux|AlmaLinux|CentOS Stream|Nobara|Bazzite)"
        r"(?:\s+Linux)?(?:\s+(\d+(?:\.\d+)?))?(?:\s+\([^)]*\))?$",
        t,
        re.IGNORECASE,
    )
    if m_el:
        distro = m_el.group(1)
        if distro.lower() == "red hat enterprise linux":
            distro = "RHEL"
        ver = m_el.group(2)
        return f"{distro} {ver}" if ver else distro

    # NixOS: "NixOS - Default" -> "NixOS"
    if re.match(r"^nixos\b", low):
        return "NixOS"

    # Gentoo: "Gentoo GNU/Linux" -> "Gentoo"
    if re.match(r"^gentoo\b", low):
        return "Gentoo"

    # Generic cleanup: strip redundant trailing "(version)" or "(rolling)" already in title
    t = re.sub(r"\s*\((?:rolling|\d+(?:\.\d+)*)\)\s*$", "", t, flags=re.IGNORECASE).strip()
    t = re.sub(r"\s+", " ", t).strip()
    return t or title


def infer_specific_class(title: str) -> str | None:
    """Return a specific aura-grub icon class if the title matches a known OS/action."""
    low = title.lower()
    if any(k in low for k in ("uefi", "firmware", "bios")):
        return "efi"
    if "windows" in low:
        return "windows"
    if any(k in low for k in ("macos", "mac os", "os x", "darwin")):
        return "macos"
    if "fedora" in low:
        return "fedora"
    if "ubuntu" in low:
        return "ubuntu"
    if "arch" in low:
        return "arch"
    if "debian" in low:
        return "debian"
    if any(k in low for k in ("reboot", "restart")):
        return "restart"
    if any(k in low for k in ("shut down", "shutdown", "power off", "poweroff", "halt")):
        return "shutdown"
    return None


def infer_fallback_class(title: str) -> str:
    """Choose a sensible aura-grub icon class for a menuentry with no --class."""
    return infer_specific_class(title) or "linux"


def inject_class(header_line: str, icon_class: str, prepend: bool = False) -> str:
    """Insert `--class <icon_class>` on a menuentry header line.

    When prepend=True and `--class` already exists, inserts before the first `--class`
    so GRUB2 matches the specific distro icon before falling back to generic classes.
    """
    if prepend:
        m = CLASS_RE.search(header_line)
        if m:
            return f"{header_line[:m.start()]}--class {icon_class} {header_line[m.start():]}"
    brace_idx = header_line.rfind("{")
    if brace_idx == -1:
        return header_line
    prefix = header_line[:brace_idx].rstrip()
    suffix = header_line[brace_idx:]
    return f"{prefix} --class {icon_class} {suffix}"


def optimize_grub_cfg_text(
    text: str,
    drop_uefi: bool = False,
    esp_roots: Iterable[Path] = DEFAULT_ESP_MOUNT_POINTS,
) -> tuple[str, list[str], list[str]]:
    """Return (optimized_text, kept_titles, pruned_titles)."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    kept: list[str] = []
    pruned: list[str] = []

    current_section = ""
    if_depth = 0
    seen_linux_main = False
    seen_osprober_keys: set[tuple[str, str]] = set()

    # Check ahead whether 40_custom already defines a UEFI Firmware / fwsetup entry
    has_custom_uefi = bool(
        re.search(
            r"### BEGIN /etc/grub\.d/40_custom ###.*?fwsetup.*?### END /etc/grub\.d/40_custom ###",
            text,
            re.DOTALL,
        )
    )
    should_drop_uefi = drop_uefi or has_custom_uefi

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]

        m_begin = SECTION_BEGIN_RE.match(line)
        if m_begin:
            current_section = Path(m_begin.group(1)).name
            out.append(line)
            i += 1
            continue

        if SECTION_END_RE.match(line):
            current_section = ""
            out.append(line)
            i += 1
            continue

        m_entry = ENTRY_START_RE.match(line)
        if m_entry:
            indent, kind, rest = m_entry.group(1), m_entry.group(2), m_entry.group(3)
            title = extract_title(line)
            classes = [m.group(2) for m in CLASS_RE.finditer(rest)]

            # Collect full block until matching closing '}'
            block_lines = [line]
            depth, in_single, in_double = scan_brace_delta(line, False, False)
            j = i + 1
            while depth > 0 and j < n:
                bline = lines[j]
                block_lines.append(bline)
                d, in_single, in_double = scan_brace_delta(bline, in_single, in_double)
                depth += d
                j += 1

            # Decide whether to keep or prune this top-level block
            keep = True
            if kind == "submenu":
                keep = False
            elif "memtest" in current_section.lower() or NON_MAIN_TITLE_RE.search(title):
                keep = False
            elif current_section in ("10_linux", "20_linux_xen"):
                if seen_linux_main:
                    keep = False
                else:
                    seen_linux_main = True
            elif current_section == "30_os-prober":
                dev_m = DEVICE_RE.search(title)
                dev_key = dev_m.group(1).lower() if dev_m else title.lower()
                primary_class = classes[0].lower() if classes else (title.split()[0].lower() if title.split() else "")
                os_key = (dev_key, primary_class)
                if os_key in seen_osprober_keys:
                    keep = False
                else:
                    seen_osprober_keys.add(os_key)
            elif current_section == "30_uefi-firmware":
                if should_drop_uefi:
                    keep = False

            if keep:
                clean_title = clean_entry_title(
                    title, current_section, block_lines, esp_roots=esp_roots
                )
                block_lines[0] = replace_title(block_lines[0], clean_title)

                lower_classes = {c.lower() for c in classes}
                if not classes:
                    fallback = infer_fallback_class(title)
                    block_lines[0] = inject_class(block_lines[0], fallback)
                elif not (lower_classes & SPECIFIC_ICON_CLASSES):
                    # e.g., 30_os-prober emits `--class gnu-linux --class gnu --class os`
                    # without a distro-specific class; prepend one if recognized, or fall
                    # back to `linux` when none of the existing classes map to an icon.
                    specific = infer_specific_class(title)
                    if specific:
                        block_lines[0] = inject_class(block_lines[0], specific, prepend=True)
                    elif not (lower_classes & AVAILABLE_ICON_CLASSES):
                        block_lines[0] = inject_class(block_lines[0], "linux", prepend=True)

                out.extend(block_lines)
                kept.append(clean_title)
            else:
                pruned.append(f"{kind}: {title}")
                # GRUB2 forbids empty `if ...; then fi` blocks; insert `true` when inside `if`.
                if if_depth > 0:
                    out.append(f"{indent}true\n")

            i = j
            continue

        # Track `if ...; then ... fi` depth outside menuentry/submenu blocks
        if IF_OPEN_RE.match(line) and not re.search(r";\s*fi\b", line):
            if_depth += 1
        elif FI_CLOSE_RE.match(line) and if_depth > 0:
            if_depth -= 1

        out.append(line)
        i += 1

    return "".join(out), kept, pruned


def find_script_check() -> str | None:
    return shutil.which("grub2-script-check") or shutil.which("grub-script-check")


def validate_grub_cfg(path: Path) -> None:
    checker = find_script_check()
    if not checker:
        return
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    result = subprocess.run(
        [checker, str(path)],
        capture_output=True,
        text=True,
        env=env,
    )
    if result.returncode != 0:
        msg = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"{checker} failed on optimized grub.cfg: {msg}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Prune submenus/secondary entries and clean OS titles in grub.cfg for aura-grub."
    )
    parser.add_argument("grub_cfg", type=Path, help="Path to grub.cfg (e.g. /boot/grub2/grub.cfg)")
    parser.add_argument(
        "--drop-uefi",
        action="store_true",
        help="Remove 30_uefi-firmware entry (use when 40_custom already adds UEFI Firmware).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Analyze and report changes without modifying grub.cfg.",
    )
    args = parser.parse_args(argv)

    cfg_path: Path = args.grub_cfg
    if not cfg_path.is_file():
        print(f"Error: grub.cfg not found: {cfg_path}", file=sys.stderr)
        return 1

    original = cfg_path.read_text(encoding="utf-8", errors="surrogateescape")
    optimized, kept, pruned = optimize_grub_cfg_text(original, drop_uefi=args.drop_uefi)

    if not kept:
        print(
            "Warning: optimization would leave 0 menu entries; keeping original grub.cfg unchanged.",
            file=sys.stderr,
        )
        return 1

    if args.dry_run:
        print(f"Kept ({len(kept)}): {', '.join(kept)}")
        print(f"Pruned ({len(pruned)}): {', '.join(pruned) if pruned else 'none'}")
        return 0

    st = cfg_path.stat()
    fd, tmp_name = tempfile.mkstemp(prefix=".aura-grub-cfg-", dir=str(cfg_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write(optimized)
        os.chmod(tmp_path, st.st_mode & 0o7777)
        validate_grub_cfg(tmp_path)
        os.replace(tmp_path, cfg_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    print(
        f"Optimized {cfg_path}: kept {len(kept)} main entry(ies), "
        f"removed {len(pruned)} blank/secondary entry(ies)."
    )
    for title in kept:
        print(f"  + {title}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
