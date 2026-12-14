#!/bin/sh
set -eu

runtime_file=/runtime-config/bot.env
while [ ! -s "$runtime_file" ]; do
    sleep 1
done

set -a
. "$runtime_file"
set +a
: "${BOT_TOKEN:?BOT_TOKEN is missing from the runtime settings database}"

exec "$@"
