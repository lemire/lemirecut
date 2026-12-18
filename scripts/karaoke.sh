#!/usr/bin/env bash
#
# karaoke.sh — one command: video in, subtitled video out.
#
# Runs the pipeline:
#   1. generate_subs.py  (transcribe -> <video>.ass + <video>.words.json)
#   2. review_subs.py    (fix misheard words, then rebuild the .ass if needed)
#        - if credentials.txt is present, Grok 4.6 first corrects the
#          automated transcript while preserving subtitle lines
#        - a GUI then opens so you can accept, tweak, or revert
#   3. burn_subs.py      (burn + trim to the spoken range -> <video>_subbed.mp4)
#
# Skip the review pause with --no-review (also skipped with no interactive
# terminal). Skip only the Grok pass with --no-grok. Extra flags go to step 1.
#
# Usage:
#   scripts/karaoke.sh myclip.mov
#   scripts/karaoke.sh myclip.mov --model medium --preset cyan   # extra args go to step 1
#   scripts/karaoke.sh myclip.mov --no-review                      # don't stop to edit
#   scripts/karaoke.sh myclip.mov --no-grok                        # GUI only, no Grok
#
set -euo pipefail

if [[ $# -lt 1 || "$1" == "-h" || "$1" == "--help" ]]; then
    echo "usage: $0 <video> [--no-review] [--no-grok] [extra generate_subs.py flags...]"
    echo "example: $0 clip.mov --model medium --preset cyan"
    echo "If credentials.txt (xAI API key) is present, Grok 4.6 corrects the"
    echo "automated transcript before the review GUI opens."
    exit 1
fi

video="$1"; shift            # remaining args (if any) are forwarded to step 1
if [[ ! -f "$video" ]]; then
    echo "error: no such file: $video" >&2
    exit 1
fi

# Pull out wrapper flags; everything else goes to generate_subs.py.
review=1
review_args=()
gen_args=()
for a in "$@"; do
    if [[ "$a" == "--no-review" ]]; then
        review=0
    elif [[ "$a" == "--no-grok" ]]; then
        review_args+=("$a")
    else
        gen_args+=("$a")
    fi
done

# uv lives in Homebrew's bin; make sure it's reachable in non-interactive shells.
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ass="${video%.*}.ass"
words="${video%.*}.words.json"

echo "==> [1/3] transcribing $video"
uv run "$here/generate_subs.py" "$video" ${gen_args[@]+"${gen_args[@]}"}

if [[ "$review" == "1" ]]; then
    grok_on=0
    if [[ -f "$here/../credentials.txt" || -f "$here/credentials.txt" || -f credentials.txt ]]; then
        grok_on=1
        for a in "${review_args[@]+"${review_args[@]}"}"; do
            [[ "$a" == "--no-grok" ]] && grok_on=0
        done
    fi
    if [[ "$grok_on" == "1" ]]; then
        echo "==> [2/3] Grok 4.6 correcting the transcript, then GUI review"
    else
        echo "==> [2/3] review the transcript in the GUI"
    fi
    rc=0
    uv run "$here/review_subs.py" "$words" \
        ${review_args[@]+"${review_args[@]}"} || rc=$?
    if [[ "$rc" == "0" ]]; then
        echo "    rebuilding subtitles from the corrected transcript"
        uv run "$here/generate_subs.py" "$video" --from-words "$words" \
            ${gen_args[@]+"${gen_args[@]}"}
    elif [[ "$rc" == "20" ]]; then
        echo "    transcript unchanged — using the original subtitles"
    else
        exit "$rc"
    fi
else
    echo "==> [2/3] skipping transcript review (--no-review)"
fi

echo "==> [3/3] burning subtitles into the video"
uv run "$here/burn_subs.py" "$video" "$ass" -y

echo "==> done: ${video%.*}_subbed.mp4"
