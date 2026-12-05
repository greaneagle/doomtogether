#!/bin/sh
set -eu

install -d -m 0700 /data /run/doomtogether
chown doomtogether:doomtogether /data /run/doomtogether
export HOME=/home/doomtogether
export XDG_RUNTIME_DIR=/run/doomtogether
export PULSE_RUNTIME_PATH=/run/doomtogether/pulse
export PULSE_SERVER=unix:/run/doomtogether/pulse/native

exec setpriv --reuid=doomtogether --regid=doomtogether --init-groups \
    /opt/doomtogether/bin/python /app/app.py
