#!/bin/sh
# Installs Panestria for the user who runs it, without root rights:
#
#   sh install.sh                 with the files of its release on GitHub
#   sh install.sh --from FOLDER   with the files of a release that you downloaded yourself
#
# It writes to two places only:
#   ~/.local/share/panestria/versions/   one folder for each version
#   ~/.local/bin/panestria               a link to the version that you use
# Settings, database and models stay as they are. To upgrade, run the install.sh of the newer release.
set -eu

version='@VERSION@' # tools/release_files.py fills this in.
source_url="https://github.com/yogeshnaren/panestria/releases/download/v$version"

say() { printf '%s\n' "$*"; }
fail() {
    say "Panestria was not installed: $*" >&2
    exit 1
}

folder=''
case "${1:-}" in
'') [ $# -eq 0 ] || fail 'use it as "sh install.sh" or "sh install.sh --from FOLDER"' ;;
--from)
    [ $# -eq 2 ] && [ -d "$2" ] || fail 'the option --from needs a folder'
    folder=$(cd "$2" && pwd)
    ;;
*) fail 'use it as "sh install.sh" or "sh install.sh --from FOLDER"' ;;
esac

[ "$(uname -s) $(uname -m)" = 'Linux x86_64' ] || fail 'it runs only on Linux with an x86-64 processor.'
[ "$(id -u)" -ne 0 ] || fail 'run it as your normal user, not as root.'
case "$version" in
@*) fail 'this copy belongs to no release. Take install.sh from a release, or make one with tools/release_files.py.' ;;
esac
command -v uv >/dev/null ||
    fail 'it needs the program uv. See https://docs.astral.sh/uv/getting-started/installation/ and then try again.'

case "${XDG_DATA_HOME:-}" in
/*) versions=$XDG_DATA_HOME/panestria/versions ;;
*) versions=$HOME/.local/share/panestria/versions ;;
esac
target=$versions/$version
link=$HOME/.local/bin/panestria

# Something else with this name stays.
if [ -e "$link" ] || [ -L "$link" ]; then
    case "$(readlink "$link" || true)" in
    "$versions"/*) ;;
    *) fail "$link exists and does not belong to an installation of this kind. Move it away first." ;;
    esac
fi

mkdir -p "$versions" "$(dirname "$link")"
exec 9>"$versions/.lock"
flock -n 9 || fail 'another installation is running.'

if [ ! -e "$target/.complete" ]; then
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    trap 'exit 130' INT TERM HUP

    wheel=panestria-$version-py3-none-any.whl
    for file in SHA256SUMS "$wheel" runtime.txt; do
        if [ -n "$folder" ]; then
            cp "$folder/$file" "$work/$file" || fail "$folder has no $file."
        else
            curl --proto '=https' --tlsv1.2 --fail --silent --show-error --location --retry 3 \
                --output "$work/$file" "$source_url/$file" || fail "$file could not be downloaded."
        fi
    done
    for file in "$wheel" runtime.txt; do
        # Exactly one line for this file, and it has to be right.
        awk -v name="$file" '$2 == name' "$work/SHA256SUMS" >"$work/expected"
        [ "$(wc -l <"$work/expected")" -eq 1 ] || fail "SHA256SUMS does not name $file."
        (cd "$work" && sha256sum --check --strict --quiet expected) || fail "$file is damaged or was changed."
    done

    say "Installing Panestria $version into $target"
    rm -rf "$target" # What an interrupted installation left.
    # From here on uv must not find a project or settings in the current folder.
    cd "$work"
    uv venv --quiet --no-config --python 3.12 "$target" || fail 'uv could not prepare Python 3.12.'
    uv pip install --quiet --no-config --python "$target/bin/python" --compile-bytecode --no-deps \
        --require-hashes -r runtime.txt || fail 'uv could not install the packages it needs. You can try again.'
    uv pip install --quiet --no-config --python "$target/bin/python" --compile-bytecode --no-deps "./$wheel" ||
        fail 'uv could not install the package.'
    [ "$("$target/bin/panestria" version)" = "$version" ] || fail 'the installed program does not start.'
    : >"$target/.complete"
fi

before=$(readlink "$link" || true)
ln -sfn "$target/bin/panestria" "$link.new"
mv -T "$link.new" "$link" # At once: there is no moment without a working command.

say "Panestria $version is installed."
case ":$PATH:" in
*":$(dirname "$link"):"*) ;;
*) say "Your shell does not look into $(dirname "$link") yet. Log out and in again, or add it to PATH." ;;
esac
if [ -n "$before" ] && [ "$before" != "$target/bin/panestria" ]; then
    say 'Next: make a backup, run "panestria db upgrade", and start "panestria serve" again.'
    say "The version before is still in $versions."
else
    say 'Next: panestria setup'
fi
