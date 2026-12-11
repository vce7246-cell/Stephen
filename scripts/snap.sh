#!/usr/bin/env bash
set -eu

root_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
snapshot_dir="$root_dir/docs/snapshots"
mkdir -p "$snapshot_dir"

case "${OS:-}" in
  Windows_NT)
    snap_python=${SNAP_PYTHON:-python}
    snap_script="$root_dir/scripts/snap_windows.py"
    if command -v wslpath >/dev/null 2>&1; then
      snap_script=$(wslpath -w "$snap_script")
    fi
    "$snap_python" "$snap_script"
    exit 0
    ;;
esac

command_name=${SNAP_COMMAND:-stephen}
staging=$(mktemp -d "$snapshot_dir/.tmux-XXXXXXXX")
session=
cleanup() {
  if [[ -n "$session" ]]; then
    tmux kill-session -t "$session" 2>/dev/null || true
  fi
  rm -rf -- "$staging"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

for width in 40 60 100 160; do
  session="stephen-snap-$width-$$"
  tmux new-session -d -s "$session" -x "$width" -y 40 "$command_name"
  if [[ -n "${SNAP_WAIT:-}" ]]; then
    sleep "$SNAP_WAIT"
  fi
  deadline=$((SECONDS + 10))
  frame="$staging/$width.txt"
  while true; do
    if ! tmux capture-pane -p -t "$session" > "$frame"; then
      echo "tmux pane closed before the ${width}-column TUI was ready" >&2
      exit 1
    fi
    if grep -Fq '│ > ' "$frame" && grep -Eq 'ctx (—|[0-9]+([.][0-9]+)?%)' "$frame"; then
      break
    fi
    if (( SECONDS >= deadline )); then
      echo "Timed out waiting for the prompt and status bar at $width columns" >&2
      exit 1
    fi
    sleep 0.1
  done
  tmux kill-session -t "$session"
  session=
done
mv -- "$staging"/*.txt "$snapshot_dir/"

