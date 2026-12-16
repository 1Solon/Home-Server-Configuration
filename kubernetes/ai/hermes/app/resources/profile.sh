# shellcheck shell=sh
# Sourced by the Hermes terminal after /etc/profile resets PATH. Flux substitutes
# braced variables in this file, so keep these unbraced.
[ -n "$CONTAINER_PATH" ] && export PATH="$CONTAINER_PATH"
