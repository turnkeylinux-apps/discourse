#!/bin/bash
# Run only inside the disposable source-test container.
set -euo pipefail
umask 077

result=${TKL_TEST_RESULT:?}
rm -f -- "$result"
test_dir=$(cd "$(dirname "$0")" && pwd)
for unit in nginx.service postfix.service docker.service turnkey-discourse.service; do
    systemctl --quiet is-active "$unit"
done
test -s /usr/local/share/discourse/runtime.sha256
test -s /var/discourse/containers/app.yml
test -s /var/lib/turnkey-discourse/network.json
seed=$(docker image inspect --format '{{.Id}}' local_discourse/turnkey-build:latest)
[[ $seed =~ ^sha256:[0-9a-f]{64}$ ]]
test "$(docker image inspect --format '{{.Id}}' local_discourse/app:latest)" = "$seed"
test "$(docker inspect --format '{{.Image}}' app)" = "$seed"
test "$(docker inspect --format '{{.State.Running}}' app)" = true
expected_revision=$(python3 -c 'import yaml; print(yaml.safe_load(open("/var/discourse/containers/app.yml"))["params"]["version"])')
actual_revision=$(docker exec app git -c safe.directory=/var/www/discourse -C /var/www/discourse rev-parse HEAD)
[[ $actual_revision =~ ^[0-9a-f]{40}$ && $actual_revision == "$expected_revision" ]]

python3 "$test_dir/v19-discourse.py"

{
    printf '%s\n' 'package_source=Discourse runtime generated from pinned upstream inputs'
    printf 'installed_version=%s\n' "$actual_revision"
    printf '%s\n' 'runtime_checks=synthetic first-use HTTPS and activation email'
    printf '%s\n' 'updater_command=not exercised'
    printf '%s\n' 'updater_result=not exercised'
    printf '%s\n' 'updater_channel=administrator-managed upstream launcher'
    printf '%s\n' 'integrity_evidence=running container matches the bundled seed image'
} >"$result"
chmod 600 "$result"
