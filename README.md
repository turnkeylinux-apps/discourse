# TurnKey Discourse source

Build the Discourse runtime first on a disposable Docker-capable builder. The
builder needs network access, Docker Buildx, Git, curl, gzip, and enough free
space for the base image, build layers, and the exported runtime. The current
amd64 QA build produced a 4.1 GB Docker image and a 1.67 GB compressed export.
The pinned runtime currently targets amd64.

```sh
tools/build-runtime /path/to/empty/build-directory
```

The command verifies the official launcher archive, pins the Discourse Docker
source, base image, app, and plugin, then writes `runtime.tar.gz` and its
checksum into `overlay/usr/local/share/discourse/`. Those generated files are
excluded from Git. Build the server image with the normal TKLDev Fab workflow
using the same source tree. Run this preparation in an isolated builder: it
executes upstream build commands with the builder's Docker daemon.

At first boot, provide a DNS name and administrator email address. Setup loads
the runtime, creates a dedicated Docker network and a Postfix listener restricted
to the app's current address, and waits for Discourse to initialize. Sign up
with the chosen email address and follow its activation message to finish
community setup. The DNS name must resolve to the server for links to work.

The runtime configuration is `/var/discourse/containers/app.yml`, persistent
data is under `/var/discourse/shared/standalone/`, and systemd controls
`turnkey-discourse.service`. Retain that data, `app.yml`, and
`/var/lib/turnkey-discourse/network.json` together when backing up or restoring
a community. The service recreates its dedicated Docker network from this
state if the network is missing. Save the installed `local_discourse/app:latest`
image and record its image ID and archive checksum with each backup:

```sh
set -o pipefail
docker image inspect local_discourse/app:latest --format '{{.Id}}' > app-image.id
docker save local_discourse/app:latest | gzip > app-image.tar.gz
sha256sum app-image.tar.gz > app-image.sha256
```

On a fresh destination, verify the checksum with `sha256sum -c app-image.sha256`,
load the archive with `docker load -i app-image.tar.gz`, and compare the loaded
image ID with `app-image.id` before starting the restored service. Use the
image that matches the backed-up database, especially after an upgrade. The app
configuration currently pins the
tested Discourse revision, so an upstream rebuild will continue using that
revision until the administrator changes it. Validate the upgrade and backup
paths before relying on them.
