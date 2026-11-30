#!/bin/sh
# Overlay signed Debian fixes until the pinned distroless runtime includes them.
# Keep the runtime binaries, package manifests and checksums from the same signed APT input.
set -eu
overlay=/distroless-updates
status="$overlay/var/lib/dpkg/status.d"
mkdir -p "$status"
cd "$(mktemp -d)"
apt-get -qq update

install_package() (
    name=$1
    version=$2
    mkdir "$name"
    cd "$name"
    apt-get -qq download "$name=$version"
    set -- ./*.deb
    test "$#" -eq 1
    test "$(dpkg-deb -f "$1" Package)" = "$name"
    test "$(dpkg-deb -f "$1" Version)" = "$version"
    dpkg-deb -x "$1" "$overlay"
    dpkg-deb -e "$1" control-files
    cp control-files/control "$status/$name"
    cp control-files/md5sums "$status/$name.md5sums"
    (cd "$overlay" && md5sum --quiet -c "/distroless-updates/var/lib/dpkg/status.d/$name.md5sums")
)

for package in libkrb5support0 libk5crypto3 libkrb5-3 libgssapi-krb5-2; do
    install_package "$package" '1.21.3-5+deb13u2'
done
install_package libzstd1 '1.5.7+dfsg-1+deb13u1'
