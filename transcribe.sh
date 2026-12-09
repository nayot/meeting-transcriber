#!/bin/sh
# Run meeting-transcriber from any folder (macOS, Linux). The transcript (and the .wav) go to the folder you are in.
#
#   ln -s /path/to/meeting-transcriber/transcribe.sh ~/Meetings/transcribe     # once, in your working folder
#   cd ~/Meetings && ./transcribe --wav                                          # same options as `uv run transcribe`
#
# Settings (.env) and the Gmail sign-in stay with the app; a .env in the working folder is read first.
set -e
unset CDPATH
TRANSCRIBER_CMD=$0                                       # how you called it, for the commands it suggests
export TRANSCRIBER_CMD

src=$0
while [ -L "$src" ]; do                                  # follow the link(s) back to the app folder
    dir=$(cd -P "$(dirname "$src")" && pwd)
    src=$(readlink "$src")
    case $src in
        /*) ;;
        *) src=$dir/$src ;;
    esac
done
app=$(cd -P "$(dirname "$src")" && pwd)

if ! command -v uv >/dev/null 2>&1; then
    echo "uv is not installed: see https://docs.astral.sh/uv/" >&2
    exit 127
fi
# -o first, so an -o of your own still wins.
exec uv run --quiet --project "$app" transcribe -o "$PWD" "$@"
