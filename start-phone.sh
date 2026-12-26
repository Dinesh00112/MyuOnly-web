#!/data/data/com.termux/files/usr/bin/bash
# Runs the player on a phone in Termux and opens it to the internet through a Cloudflare tunnel.
# With a tunnel token in .tunnel-token the address stays the same. Without one, each start gets a new trycloudflare.com address.
cd "$(dirname "$0")" || exit 1
command -v termux-wake-lock >/dev/null && termux-wake-lock  # keeps running with the screen off
trap 'kill $(jobs -p) 2>/dev/null; termux-wake-unlock 2>/dev/null' EXIT
trap 'exit' INT TERM
(while :; do .venv/bin/python server.py --share >> .server.log 2>&1; sleep 5; done) &
while :; do
  if [ -s .tunnel-token ]; then
    cloudflared tunnel --no-autoupdate run --token-file .tunnel-token > .tunnel.log 2>&1
  else
    cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8771 > .tunnel.log 2>&1
  fi
  sleep 10  # no internet yet, or the connection ended: try again
done
