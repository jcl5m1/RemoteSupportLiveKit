#!/usr/bin/env bash
# One-time root setup on gx10 for the redroid Android emulator (scripts/gx10-android/emu.sh).
#
#   sudo bash scripts/gx10-android/setup-binder.sh
#
# redroid runs Android in Docker. Android needs the kernel "binder" IPC
# driver. The gx10 kernel ships it as a module (binder_linux), but the module
# is not loaded. This script loads it and makes it load again after each
# reboot. It asks before it changes anything.
#
# On kernel 6.17 the module does not create /dev/binder on the host. It
# registers the "binder" filesystem (binderfs). redroid (--privileged) mounts
# its own binderfs inside the container, so the host needs only the module.
set -euo pipefail

MODULE=binder_linux
DEVICES=binder,hwbinder,vndbinder
LOAD_CONF=/etc/modules-load.d/redroid-binder.conf
OPTS_CONF=/etc/modprobe.d/redroid-binder.conf

[[ $(id -u) -eq 0 ]] || { echo "Run this script as root: sudo bash $0"; exit 1; }

cat <<EOF
This script prepares gx10 for the redroid Android emulator.

Why: Android needs the kernel binder driver. The kernel has it as the module
"$MODULE", but the module is not loaded now.

What it will do:
  1. Load the module now:
       modprobe $MODULE devices=$DEVICES
     This registers the binder filesystem (binderfs). On this kernel it
     does not create /dev/binder on the host. That is normal: redroid
     mounts its own binderfs inside its container.
  2. Write $OPTS_CONF with:
       options $MODULE devices=$DEVICES
     so the module always gets the same three devices.
  3. Write $LOAD_CONF with:
       $MODULE
     so the module loads again after each reboot.
  4. Mount binderfs at /dev/binderfs for this boot, only to show that the
     devices work. redroid does not need this mount.

It does not install packages, change Docker, or reboot.
To undo: delete the two .conf files, then run: umount /dev/binderfs; rmmod $MODULE

EOF

current=$(lsmod | awk -v m="$MODULE" '$1==m {print "loaded"}')
echo "Now: module $MODULE is ${current:-not loaded}."
if grep -qw binder /proc/filesystems; then echo "Now: binderfs is available."; else echo "Now: binderfs is not available."; fi
echo

read -r -p "Continue? [y/N] " answer
[[ $answer == [yY] || $answer == [yY][eE][sS] ]] || { echo "No changes made."; exit 0; }

echo
echo "Step 1: loading $MODULE ..."
if [[ -n $current ]]; then
  echo "  The module is already loaded. It keeps its current devices."
else
  modprobe "$MODULE" devices="$DEVICES"
  echo "  Done."
fi

echo "Step 2: writing $OPTS_CONF ..."
echo "options $MODULE devices=$DEVICES" > "$OPTS_CONF"
echo "  Done."

echo "Step 3: writing $LOAD_CONF ..."
echo "$MODULE" > "$LOAD_CONF"
echo "  Done."

echo "Step 4: mounting binderfs at /dev/binderfs ..."
if mountpoint -q /dev/binderfs 2>/dev/null; then
  echo "  Already mounted."
elif grep -qw binder /proc/filesystems; then
  mkdir -p /dev/binderfs
  if mount -t binder binder /dev/binderfs; then echo "  Done."; else echo "  Mount failed. This is not fatal: redroid mounts its own binderfs."; fi
else
  echo "  binderfs is not available. Step 1 did not work."
fi

echo
echo "Result:"
lsmod | grep -w "$MODULE" || echo "  WARNING: $MODULE is not loaded."
if grep -qw binder /proc/filesystems; then echo "  binderfs: available"; else echo "  WARNING: binderfs is not available."; fi
find /dev/binderfs -maxdepth 1 -mindepth 1 -printf '  %p\n' 2>/dev/null || true
echo "  $OPTS_CONF: $(cat "$OPTS_CONF")"
echo "  $LOAD_CONF: $(cat "$LOAD_CONF")"
echo
if [[ -e /dev/binder ]] || grep -qw binder /proc/filesystems; then
  echo "Setup is complete. Reply \"done\" in Discord so the agent can start the emulator."
else
  echo "Setup did not make binder available. Send this output to the agent."
  exit 1
fi
