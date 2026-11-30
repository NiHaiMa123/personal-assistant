#!/bin/sh
set -eu
umask 077
mode=$1
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
work=$(mktemp -d /tmp/pa-quota.XXXXXXXX)
root="$work/root"
cleanup() {
    if [ "$(systemctl show pa-media-work.service -p RootDirectory --value 2>/dev/null)" = "$root" ]; then
        sudo -n systemctl stop pa-media-work.service >/dev/null 2>&1 || :
    fi
    # The system manager creates root-owned mount propagation directories.
    if [ -d "$root/run" ]; then
        sudo -n find "$root/run" -xdev -depth -type d -empty -delete
    fi
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
mkdir -p "$root/usr" "$root/work" "$root/var" "$root/dev"
chmod 0755 "$root" "$root/usr" "$root/work" "$root/var" "$root/dev"
ln -s usr/bin "$root/bin"
ln -s usr/lib "$root/lib"
if [ -d /lib64 ]; then ln -s usr/lib64 "$root/lib64"; fi
ln -s /work "$root/tmp"
ln -s /work "$root/var/tmp"
case "$mode" in
    probe)
        cp -- "$here/media_quota_probe.py" "$root/probe.py"
        chmod 0444 "$root/probe.py"
        set -- /probe.py ;;
    captions|fixture|ocr-fixture)
        decoder=${PA_FFMPEG:-$(command -v ffmpeg || :)}
        if [ ! -f "$decoder" ] || [ ! -x "$decoder" ]; then
            echo 'A local Linux FFmpeg executable is required.' >&2
            exit 1
        fi
        cp -- "$decoder" "$root/ffmpeg"
        chmod 0555 "$root/ffmpeg"
        cp -- "$here/../assistant_cli/media_captions.py" "$root/media_captions.py"
        chmod 0444 "$root/media_captions.py"
        set -- /media_captions.py --worker
        if [ "$mode" = fixture ] || [ "$mode" = ocr-fixture ]; then
            cp -- "$here/media_captions_oneshot.py" "$root/fixture.py"
            chmod 0444 "$root/fixture.py"
            set -- /fixture.py
            if [ "$mode" = ocr-fixture ]; then
                test -x "$PA_OCR_USR/bin/tesseract"
                cp -R -- "$PA_OCR_USR" "$root/ocr"
                chmod -R a+rX "$root/ocr"
                set -- /fixture.py --ocr
            fi
        fi ;;
    *) exit 2 ;;
esac
# A fixed transient unit name also prevents concurrent runs of this rehearsal.
sudo -n systemd-run --quiet --pipe --wait --collect --unit=pa-media-work \
    -p Type=oneshot -p User=nobody -p Group=nogroup -p "RootDirectory=$root" \
    -p MountAPIVFS=no -p BindReadOnlyPaths=/usr -p ProtectSystem=strict -p ReadWritePaths=/work \
    -p "TemporaryFileSystem=/work:rw,nosuid,nodev,noexec,size=8M,nr_inodes=256,mode=1777" \
    -p PrivateNetwork=yes -p PrivateTmp=no -p NoNewPrivileges=yes -p CapabilityBoundingSet= \
    -p RestrictNamespaces=yes -p WorkingDirectory=/work -p MemoryMax=192M -p TasksMax=32 \
    -p TimeoutStartSec=25s /usr/bin/env -i PATH=/usr/bin:/bin HOME=/work TMPDIR=/work \
    /usr/bin/python3 -IB "$@"
