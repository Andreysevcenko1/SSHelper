# Fly deployment with Gram

The existing SSHelper database gate remains mandatory. The same machine can also
run the pinned Gram revision, with separate Python dependencies and environment.
Gram stays stopped until `/data/.grambot-ready` exists.

On the original Gram host, run `prepare_grambot.py` with the live systemd main
PID and a new private directory. It checks the source revision, captures only
Gram settings, and creates a checked SQLite preview. Treat
`grambot-config.json` as a secret; transfer it to `/data` with mode `0600`.

Before cutover, deploy the image with Gram's gate closed, transfer the preview
database, and run `python /app/supervisor.py --check-gram` on Fly. Then stop
Gram on the original host, take a fresh SQLite backup, transfer and verify that
final backup, and only then create `/data/.grambot-ready`. Never run Gram on
both hosts simultaneously. If an SSH operation times out, verify the gate and
running processes before attempting a rollback or starting either copy.

Removing the Gram gate stops Gram without stopping SSHelper. The 512 MB machine
and Fly usage allowance are not guaranteed to accommodate both bots; monitor
memory and billing after cutover.
