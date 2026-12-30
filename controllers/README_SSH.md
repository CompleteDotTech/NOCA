# SSH-accessible targets

SSH provides remote setup and a way to start processes; clients call the controller
HTTPS APIs directly once those processes are running. You can deploy from source
or copy a native package without registering a NOCA VM or creating a sandbox.
For computer input and visible browser operation, start processes as the intended
interactive desktop user.

## Prepare the target

For a source deployment, clone the repository on the target and install the
dependencies for its operating system. Follow the
[controller installation guide](README.md#install-from-source). On Windows,
use the [standalone PowerShell commands](docs/deployment.md#source-launches).
To deploy native binaries, use the
[packaged launchers](docs/deployment.md#packaged-launchers).

## Credentials and transport

Prepare the target's server certificate/key and private token file using
[standalone deployment](docs/deployment.md#standalone-credentials-and-tls).
Configure absolute **target-side** paths in the launched processes. Supply the
issuing CA and token to clients. Ensure the certificate covers the hostname or
IP address they use.
An open SSH port or a successful repository clone does not establish authenticated
controller readiness.

Native package deployment instead uses the [packaged launchers](docs/deployment.md#packaged-launchers)
with the same transport requirements. The optional `noca vm add` workflow can
manage signed packages and target registration; see [SSH trust](../docs/ssh-transport.md)
and [package compatibility](docs/deployment.md#secure-linux-package-compatibility).

An SSH connection does not itself establish desktop readiness. Controllers must run with the intended interactive user's display/session environment. Check authenticated HTTPS health, then root discovery and observations before input.

## Manual source startup

After installing source dependencies into `controllers/venv`, run each command in a separate terminal from `controllers/`. Export absolute TLS certificate, key, and token-file paths as described in [deployment](docs/deployment.md), and preserve the interactive desktop environment. Browser and terminal imports require the controllers directory on `PYTHONPATH`:

```bash
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
(cd browser_controller && exec ../venv/bin/python launcher.py)
```

```bash
exec venv/bin/python -m computer_controller.run_server
```

```bash
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
(cd terminal_controller && exec ../venv/bin/python run_server.py)
```

These commands run in the foreground. For unattended operation, configure the platform process manager with the same
working directory, credentials, and desktop-session environment, or use the
packaged launchers. The CLI can optionally manage that deployment. A remote shell must have access to the intended desktop session before the computer or graphical browser controller can work.
