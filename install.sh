#!/usr/bin/env bash
# aura-grub installer — transparent, auditable GRUB2 theme installer
#
# System changes performed on install:
#   1. Copies theme assets to /boot/grub2/themes/<theme> (or /boot/grub/themes/<theme>)
#   2. Backs up /etc/default/grub -> /etc/default/grub.aura.bak (once)
#      and sets GRUB_THEME, GRUB_TIMEOUT, GRUB_DEFAULT, GRUB_GFXMODE
#   3. (--power-buttons) Appends UEFI Firmware, Reboot, Shut Down to /etc/grub.d/40_custom
#   4. Regenerates grub.cfg via grub2-mkconfig or update-grub
#   5. (default; disable with --no-clean-menu) Prunes submenus and non-main kernel/blank entries
#      from grub.cfg so only each OS's main boot entry appears without empty slots
#
# Use --uninstall to revert /etc/default/grub, remove themes & power entries, and rebuild grub.cfg.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GRUB_DEFAULT_FILE="/etc/default/grub"
GRUB_BACKUP_FILE="/etc/default/grub.aura.bak"
CUSTOM_40="/etc/grub.d/40_custom"
OPTIMIZER_INSTALL_DIR="/usr/local/libexec/aura-grub"
OPTIMIZER_INSTALLED="${OPTIMIZER_INSTALL_DIR}/optimize_grub_cfg.py"
KERNEL_INSTALL_HOOK="/etc/kernel/install.d/99-zz-aura-grub.install"
KERNEL_POSTINST_HOOK="/etc/kernel/postinst.d/zzz-aura-grub"
KERNEL_POSTRM_HOOK="/etc/kernel/postrm.d/zzz-aura-grub"
MARKER_START="# --- aura-grub power buttons start ---"
MARKER_END="# --- aura-grub power buttons end ---"

THEME="aura-light"
TIMEOUT="5"
DEFAULT_ENTRY="0"
POWER_BUTTONS=false
CLEAN_MENU=true
UNINSTALL=false

usage() {
    cat <<'EOF'
Usage: sudo ./install.sh [OPTIONS]

Options:
  --theme <aura-light|aura-dark>   Theme variant to install (default: aura-light)
  --timeout <seconds>              GRUB menu timeout in seconds (default: 5)
  --default <index|saved>          Default boot entry (default: 0)
  --power-buttons                  Add UEFI Firmware, Reboot, Shut Down entries
  --no-clean-menu                  Keep all submenus and secondary kernel entries
  --uninstall                      Restore backup and remove aura-grub completely
  -h, --help                       Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --theme)         THEME="${2:-}"; shift 2 ;;
        --timeout)       TIMEOUT="${2:-}"; shift 2 ;;
        --default)       DEFAULT_ENTRY="${2:-}"; shift 2 ;;
        --power-buttons) POWER_BUTTONS=true; shift ;;
        --no-clean-menu) CLEAN_MENU=false; shift ;;
        --uninstall)     UNINSTALL=true; shift ;;
        -h|--help)       usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
    esac
done

if [[ $EUID -ne 0 ]]; then
    echo "Error: please run with sudo (e.g., sudo ./install.sh)" >&2
    exit 1
fi

detect_grub_paths() {
    if [[ -d /boot/grub2 ]]; then
        THEME_BASE="/boot/grub2/themes"
        # Modern Fedora/RHEL (34+) stores the main config at /boot/grub2/grub.cfg even on UEFI
        GRUB_CFG="/boot/grub2/grub.cfg"
    elif [[ -d /boot/grub ]]; then
        THEME_BASE="/boot/grub/themes"
        GRUB_CFG="/boot/grub/grub.cfg"
    else
        echo "Error: neither /boot/grub2 nor /boot/grub found." >&2
        exit 1
    fi
}

rebuild_grub_cfg() {
    # Run under LC_ALL=C: some locales (e.g. ko) use %2$s positional specifiers
    # in grub.mo, which breaks bash's builtin printf in grub-mkconfig_lib.
    if command -v update-grub >/dev/null 2>&1; then
        LC_ALL=C update-grub
    elif command -v grub2-mkconfig >/dev/null 2>&1; then
        LC_ALL=C grub2-mkconfig -o "$GRUB_CFG"
    elif command -v grub-mkconfig >/dev/null 2>&1; then
        LC_ALL=C grub-mkconfig -o "$GRUB_CFG"
    else
        echo "Error: no grub2-mkconfig / grub-mkconfig / update-grub found." >&2
        exit 1
    fi
}

set_grub_var() {
    local key="$1" val="$2"
    if grep -qE "^#?${key}=" "$GRUB_DEFAULT_FILE"; then
        sed -i "s|^#*${key}=.*|${key}=${val}|" "$GRUB_DEFAULT_FILE"
    else
        echo "${key}=${val}" >> "$GRUB_DEFAULT_FILE"
    fi
}

remove_power_buttons() {
    if [[ -f "$CUSTOM_40" ]] && grep -qF "$MARKER_START" "$CUSTOM_40"; then
        sed -i "/${MARKER_START}/,/${MARKER_END}/d" "$CUSTOM_40"
    fi
}

remove_clean_menu_hooks() {
    rm -f "$KERNEL_INSTALL_HOOK" "$KERNEL_POSTINST_HOOK" "$KERNEL_POSTRM_HOOK"
    rm -rf "$OPTIMIZER_INSTALL_DIR"
}

install_clean_menu_hooks() {
    local src_optimizer="${SCRIPT_DIR}/src/optimize_grub_cfg.py"
    if [[ ! -f "$src_optimizer" ]]; then
        return
    fi

    install -d -m 0755 "$OPTIMIZER_INSTALL_DIR"
    install -m 0755 "$src_optimizer" "$OPTIMIZER_INSTALLED"

    # Fedora / systemd kernel-install: runs after 99-grub-mkconfig.install
    if [[ -d /etc/kernel/install.d || -d /usr/lib/kernel/install.d ]]; then
        install -d -m 0755 /etc/kernel/install.d
        cat > "$KERNEL_INSTALL_HOOK" <<EOF
#!/usr/bin/env bash
# Managed by aura-grub — re-apply grub.cfg cleanup after kernel-install rebuilds grub.cfg.

case "\${1:-}" in
    add|remove)
        if [[ -f "${OPTIMIZER_INSTALLED}" ]] && command -v python3 >/dev/null 2>&1; then
            for cfg in /boot/grub2/grub.cfg /boot/grub/grub.cfg; do
                if [[ -f "\$cfg" ]]; then
                    python3 "${OPTIMIZER_INSTALLED}" "\$cfg" >/dev/null 2>&1 || true
                    break
                fi
            done
        fi
        ;;
esac
exit 0
EOF
        chmod 0755 "$KERNEL_INSTALL_HOOK"
    fi

    # Debian / Ubuntu: runs after zz-update-grub on kernel install/remove
    for hook in "$KERNEL_POSTINST_HOOK" "$KERNEL_POSTRM_HOOK"; do
        local hook_dir
        hook_dir="$(dirname "$hook")"
        if [[ -d "$hook_dir" ]]; then
            cat > "$hook" <<EOF
#!/usr/bin/env bash
# Managed by aura-grub — re-apply grub.cfg cleanup after update-grub rebuilds grub.cfg.

if [[ -f "${OPTIMIZER_INSTALLED}" ]] && command -v python3 >/dev/null 2>&1; then
    for cfg in /boot/grub/grub.cfg /boot/grub2/grub.cfg; do
        if [[ -f "\$cfg" ]]; then
            python3 "${OPTIMIZER_INSTALLED}" "\$cfg" >/dev/null 2>&1 || true
            break
        fi
    done
fi
exit 0
EOF
            chmod 0755 "$hook"
        fi
    done
}

add_power_buttons() {
    remove_power_buttons
    cat >> "$CUSTOM_40" <<EOF
${MARKER_START}
if [ "\${grub_platform}" = "efi" ]; then
    menuentry "UEFI Firmware" --class efi {
        fwsetup
    }
fi
menuentry "Reboot" --class restart {
    reboot
}
menuentry "Shut Down" --class shutdown {
    halt
}
${MARKER_END}
EOF
    chmod +x "$CUSTOM_40"
}

detect_grub_paths

if [[ "$UNINSTALL" == true ]]; then
    echo "Uninstalling aura-grub..."
    rm -rf "${THEME_BASE}/aura-light" "${THEME_BASE}/aura-dark"
    remove_power_buttons
    remove_clean_menu_hooks
    if [[ -f "$GRUB_BACKUP_FILE" ]]; then
        cp -a "$GRUB_BACKUP_FILE" "$GRUB_DEFAULT_FILE"
        rm -f "$GRUB_BACKUP_FILE"
        echo "Restored $GRUB_DEFAULT_FILE from $GRUB_BACKUP_FILE"
    fi
    rebuild_grub_cfg
    echo "Done. aura-grub has been removed."
    exit 0
fi

if [[ "$THEME" != "aura-light" && "$THEME" != "aura-dark" ]]; then
    echo "Error: --theme must be 'aura-light' or 'aura-dark'" >&2
    exit 1
fi

SRC_THEME="${SCRIPT_DIR}/themes/${THEME}"
if [[ ! -d "$SRC_THEME" ]]; then
    echo "Error: theme directory not found: $SRC_THEME" >&2
    exit 1
fi

[[ -f "$GRUB_BACKUP_FILE" ]] || cp -a "$GRUB_DEFAULT_FILE" "$GRUB_BACKUP_FILE"

mkdir -p "$THEME_BASE"
rm -rf "${THEME_BASE:?}/${THEME}"
cp -r "$SRC_THEME" "${THEME_BASE}/${THEME}"

set_grub_var "GRUB_THEME" "\"${THEME_BASE}/${THEME}/theme.txt\""
set_grub_var "GRUB_TIMEOUT" "$TIMEOUT"
set_grub_var "GRUB_DEFAULT" "$DEFAULT_ENTRY"
set_grub_var "GRUB_GFXMODE" "\"1920x1080,auto\""
set_grub_var "GRUB_TERMINAL_OUTPUT" "\"gfxterm\""

if [[ "$CLEAN_MENU" == true ]]; then
    set_grub_var "GRUB_DISABLE_SUBMENU" "false"
    set_grub_var "GRUB_DISABLE_RECOVERY" "\"true\""
    if grep -qE '^#?GRUB_ENABLE_BLSCFG=' "$GRUB_DEFAULT_FILE" || [[ -d /boot/loader/entries ]]; then
        set_grub_var "GRUB_ENABLE_BLSCFG" "false"
    fi
fi

if [[ "$POWER_BUTTONS" == true ]]; then
    add_power_buttons
fi

rebuild_grub_cfg

if [[ "$CLEAN_MENU" == true ]]; then
    OPTIMIZER="${SCRIPT_DIR}/src/optimize_grub_cfg.py"
    if [[ -f "$OPTIMIZER" ]] && command -v python3 >/dev/null 2>&1; then
        OPT_ARGS=()
        [[ "$POWER_BUTTONS" == true ]] && OPT_ARGS+=(--drop-uefi)
        python3 "$OPTIMIZER" "${OPT_ARGS[@]}" "$GRUB_CFG"
        install_clean_menu_hooks
    else
        echo "Warning: python3 or $OPTIMIZER not found; skipping grub.cfg menu optimization." >&2
    fi
else
    remove_clean_menu_hooks
fi

echo "Installed ${THEME} -> ${THEME_BASE}/${THEME}"
