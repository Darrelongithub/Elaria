#!/bin/sh
# Elaria native launcher v4. Same bind path; no browser invocation or fallback.
LAUNCH=/home/darrel/.config/elaria-console-native-v4/native_launch.py
SHA=9e28e399a7d1b977b432c794ce350c5f430071a45fe5bf5dfbf80ed9a35f29fd
if [ "$(/usr/bin/sha256sum "$LAUNCH" 2>/dev/null)" != "$SHA  $LAUNCH" ]; then
  printf '%s\n' 'STOP: native launcher checksum mismatch; no fallback.' >&2
  exit 2
fi
exec /usr/bin/python3 -IB "$LAUNCH"
