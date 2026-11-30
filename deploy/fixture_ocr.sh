#!/bin/sh
# Assemble an optional test runtime from the host's authenticated Ubuntu package indexes.
# Run as the staging user. No packages are installed or configured on the host.
set -eu
export LC_ALL=C
dest=$1
mkdir -p "$dest/debs" "$dest/runtime"
cd "$dest/debs"
apt-get -s --no-install-recommends install tesseract-ocr tesseract-ocr-eng tesseract-ocr-chi-sim > plan
awk '/^Inst / { print $2 }' plan > packages
printf '%s\n' tesseract-ocr tesseract-ocr-eng tesseract-ocr-chi-sim >> packages
sort -u packages > selected
xargs -r apt-get -qq download < selected
for archive in ./*.deb; do
    dpkg-deb -x "$archive" "$dest/runtime"
done
