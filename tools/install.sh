#!/bin/sh
# Installs Panestria for the user who runs it, without root rights:
#
#   sh install.sh                 downloads the files of its release from GitHub
#   sh install.sh --from FOLDER   takes them from a folder
#
# It writes to:
#   ~/.local/share/panestria/versions/   one folder for each version ($XDG_DATA_HOME counts)
#   ~/.local/bin/panestria               a link to the version that you use
# The program uv does the installation. It keeps a copy of the packages in its own cache, and fetches Python 3.12
# into its own folder if it has not done so before.
#
# Settings, database and models stay as they are. To upgrade, run the install.sh of the newer release.
set -eu
unset PYTHONHOME PYTHONPATH # They belong to another Python, and would keep this one from starting.

# tools/release_files.py fills these in. So whoever trusts this file can trust everything that it installs.
version='@VERSION@'
wheel_sha256='@WHEEL_SHA256@'
runtime_sha256='@RUNTIME_SHA256@'
source_url="https://github.com/yogeshnaren/panestria/releases/download/v$version"

say() { printf '%s\n' "$*"; }
fail() {
    say "Panestria was not installed: $*" >&2
    exit 1
}
usage='use it as "sh install.sh" or "sh install.sh --from FOLDER"'

folder=''
case "${1:-}" in
'') [ $# -eq 0 ] || fail "$usage" ;;
--from)
    [ $# -eq 2 ] || fail "$usage"
    case "$2" in /*) folder=$2 ;; *) folder=$PWD/$2 ;; esac
    [ -d "$folder" ] || fail "there is no folder $folder."
    ;;
*) fail "$usage" ;;
esac

[ "$(uname -s) $(uname -m)" = 'Linux x86_64' ] || fail 'it runs only on Linux with an x86-64 processor.'
[ "$(id -u)" -ne 0 ] || fail 'run it as your normal user, not as root.'
case "$version" in
@*) fail 'this copy belongs to no release. Take install.sh from a release, or make one with tools/release_files.py.' ;;
esac
command -v uv >/dev/null ||
    fail 'it needs the program uv. See https://docs.astral.sh/uv/getting-started/installation/ and then try again.'
for tool in flock mktemp readlink sha256sum; do
    command -v "$tool" >/dev/null || fail "it needs the program $tool. Install it and try again."
done
[ -n "$folder" ] || command -v curl >/dev/null || fail 'it needs the program curl. Install it and try again.'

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
    *) fail "$link exists and does not lead into $versions. If you do not need it, move it away and try again." ;;
    esac
fi

mkdir -p "$versions" "$(dirname "$link")"
exec 9>"$versions/.lock"
flock -n 9 || fail 'another installation is running.'

works() { [ -e "$target/.complete" ] && [ "$("$target/bin/panestria" version 2>/dev/null)" = "$version" ]; }

if ! works; then
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    trap 'exit 130' INT TERM HUP

    get() { # name, SHA-256
        if [ -n "$folder" ]; then
            cp "$folder/$1" "$work/$1" || fail "$folder has no $1."
        else
            curl --proto '=https' --tlsv1.2 --fail --silent --show-error --location --retry 3 \
                --output "$work/$1" "$source_url/$1" || fail "$1 could not be downloaded."
        fi
        [ "$(sha256sum <"$work/$1")" = "$2  -" ] || fail "$1 is damaged or was changed."
    }
    wheel=panestria-$version-py3-none-any.whl
    get "$wheel" "$wheel_sha256"
    get runtime.txt "$runtime_sha256"

    say "Installing Panestria $version into $target"
    rm -rf "$target" # What an interrupted installation left, or one that does not work any more.
    # From here on uv must not find a project or settings in the current folder.
    cd "$work"
    # A Python of the system could change or disappear with its next update.
    uv venv --quiet --no-config --managed-python --python 3.12 "$target" || fail 'uv could not prepare Python 3.12.'
    # Only finished packages: to build one, uv would fetch tools that nobody has checked.
    uv pip install --quiet --no-config --python "$target/bin/python" --compile-bytecode --no-deps \
        --only-binary :all: --require-hashes -r runtime.txt ||
        fail 'uv could not install the packages it needs. You can try again.'
    uv pip install --quiet --no-config --python "$target/bin/python" --compile-bytecode --no-deps "./$wheel" ||
        fail 'uv could not install the package.'
    sync -f "$target" 2>/dev/null || sync # Or a power cut could leave empty files behind the mark.
    : >"$target/.complete"
    works || fail 'the installed program does not start.'
fi

new=$(mktemp -u "$link.XXXXXXXX")
ln -s "$target/bin/panestria" "$new"
# At once: there is no moment without a working command.
mv -T "$new" "$link" || {
    rm -f "$new"
    fail "$link could not be made."
}

say "Panestria $version is installed."
case ":$PATH:" in
*":$(dirname "$link"):"*) ;;
*) say "Your shell does not look into $(dirname "$link") yet. Log out and in again, or add it to PATH." ;;
esac
for other in "$versions"/*/; do
    [ "$other" = "$target/" ] || {
        say 'If an older version still runs, stop it. Then run "panestria setup": it says whether the database first needs'
        say "a backup and an upgrade. The older version is still in $versions."
        exit 0
    }
done
say 'Next: panestria setup'
