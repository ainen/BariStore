#!/bin/sh
# Side-by-side installer for the BariStore Git-release-source pilot.
if [ "${TERM_PROGRAM:-}" != "a-Shell" ]; then
    printf '%s\n' 'Run this installer in a-Shell or a-Shell mini.'
    exit 1
fi

COMMIT=9f2639d3056ef71c53cfbee5bc123f978dfc4fed
ROOT="$HOME/Documents/.baristore-test"
BIN="$HOME/Documents/bin"
BUILD="$ROOT/build-$COMMIT"
WORK="$ROOT/install-$$"
COMMAND="$BIN/baristore-test"
TMP_COMMAND="$COMMAND.tmp-$$"
umask 077

install_test() {
    mkdir -p "$ROOT" "$BIN" && mkdir "$WORK" || return 1
    if [ ! -d "$BUILD" ]; then
        printf '%s\n' 'Downloading BariStore Test...'
        curl -fsSL -o "$WORK/source.tar.gz" "https://codeload.github.com/ainen/BariStore/tar.gz/$COMMIT" &&
            tar -xzf "$WORK/source.tar.gz" -C "$WORK" &&
            python3 "$WORK/BariStore-$COMMIT/baristore/validate.py" &&
            mv "$WORK/BariStore-$COMMIT" "$BUILD" || return 1
    fi
    cat > "$TMP_COMMAND" <<'PY'
#!/usr/bin/env python3
import os
import sys

root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".baristore-test")
os.environ["BARISTORE_HOME"] = os.path.join(root, "state")
sys.path.insert(0, os.path.join(root, "build-9f2639d3056ef71c53cfbee5bc123f978dfc4fed"))
from baristore import launcher

if sys.argv[1:2] == ["update"]:
    sys.exit("This is a pinned test build. Re-run its installer instead.")
sys.exit(launcher.run(sys.argv[1:]))
PY
    chmod 755 "$TMP_COMMAND" &&
        python3 "$TMP_COMMAND" --version &&
        mv -f "$TMP_COMMAND" "$COMMAND"
}

if install_test; then
    rm -rf "$WORK"
    printf '\n%s\n' 'BariStore Test (PR candidate 9f2639d) installed. Type baristore-test to open it.'
else
    rm -rf "$WORK"
    rm -f "$TMP_COMMAND"
    printf '%s\n' 'BariStore Test could not be installed. Your regular BariStore was not changed.' >&2
    exit 1
fi
