#!/bin/sh
# Offline rehearsal with synthetic state and a newly generated disposable recipient.
set -eu
umask 077
cd "$(dirname "$0")/.."
work=$(mktemp -d /tmp/pa-recovery.XXXXXXXX)
cleanup() {
    for ring in sender receiver; do
        gpgconf --homedir "$work/$ring" --kill gpg-agent >/dev/null 2>&1 || :
    done
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
mkdir "$work/sender" "$work/receiver" "$work/unpacked"
export PYTHONDONTWRITEBYTECODE=1
mode=${1:-local}
revision=${2:-ffffffffffffffffffffffffffffffffffffffff}
case "$mode" in local|export-synthetic) ;; *) exit 2 ;; esac
python3 -m deploy.recovery_fixture prepare "$work" "$revision"
if [ "$mode" = export-synthetic ]; then
    cat > "$work/public.gpg"
    listing=$(gpg --homedir "$work/sender" --batch --with-colons --show-keys "$work/public.gpg" 2>/dev/null)
    test "$(printf '%s\n' "$listing" | awk -F: '$1=="pub"{n++} END {print n+0}')" = 1
    fingerprint=$(printf '%s\n' "$listing" | awk -F: '$1=="fpr"{print $10;exit}')
    test -n "$fingerprint"
else
    gpg --homedir "$work/receiver" --batch --pinentry-mode loopback --passphrase '' \
        --quick-generate-key 'Synthetic drill <drill@example.invalid>' rsa2048 encr 1d >/dev/null 2>&1
    fingerprint=$(gpg --homedir "$work/receiver" --batch --with-colons --list-keys 2>/dev/null | awk -F: '$1=="fpr"{print $10;exit}')
    test -n "$fingerprint"
    gpg --homedir "$work/receiver" --batch --output "$work/public.gpg" --export "$fingerprint"
fi
gpg --homedir "$work/sender" --batch --import "$work/public.gpg" >/dev/null 2>&1
tar -C "$work/bundles" -cf "$work/synthetic.tar" assistant profile knowledge digest qq-claims
gpg --homedir "$work/sender" --batch --trust-model always --recipient "$fingerprint" \
    --output "$work/synthetic.gpg" --encrypt "$work/synthetic.tar"
if gpg --homedir "$work/sender" --batch --decrypt "$work/synthetic.gpg" >/dev/null 2>&1; then
    echo 'Encryption-only keyring unexpectedly decrypted the bundle' >&2; exit 1
fi
if [ "$mode" = export-synthetic ]; then
    cat "$work/synthetic.gpg"
    exit 0
fi
gpg --homedir "$work/receiver" --batch --output "$work/restored.tar" --decrypt "$work/synthetic.gpg" 2>/dev/null
tar -C "$work/unpacked" -xf "$work/restored.tar"
python3 -m deploy.recovery_fixture verify "$work" "$revision"
