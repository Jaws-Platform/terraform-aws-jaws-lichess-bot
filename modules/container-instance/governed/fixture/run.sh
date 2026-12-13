#!/bin/sh
set -eu
scenario=${1:?scenario required}
mkdir -m 0700 /fixture-state /etc/braveheart-governed
mkdir -p /opt/braveheart-governed/v2 /fixture-bin
install -m 0644 /source/governed/adapter.py /source/files/container-records-sync.py /opt/braveheart-governed/v2/
install -m 0755 /source/governed/fixture/backend.py /fixture-bin/backend
ln -s backend /fixture-bin/docker
ln -s backend /fixture-bin/aws
# Execute the exact document command while substituting the service-manager
# boundary inside this container. Real systemd and SSM are development checks.
ln -s /fixture-bin/backend /usr/bin/systemd-run
cat >/etc/braveheart-governed/config.env <<'ENV'
AWS_REGION='us-east-1'
IMAGE_REPOSITORY='111111111111.dkr.ecr.us-east-1.amazonaws.com/lichess-bot'
INSTANCE_ID='i-0123456789abcdef0'
BOT_NAME='FixtureBot'
RECORDS_BUCKET='dev-fixture-records'
RECORDS_PREFIX='records/'
RECORDS_CONTAINER_PATH='/opt/lichess-bot/game_records'
CONTAINER_ENV=''
SECRET_PARAMETERS='LICHESS_TOKEN=/dev-fixture/lichess-token'
LOG_GROUP='/dev-fixture/bot'
DRAIN_SECONDS='10'
STOP_SIGNAL='SIGINT'
STOP_POLL_SECONDS='0.05'
HEALTH_SECONDS='1'
HEALTH_LOG_PATTERN='awaiting challenges'
ENV
if [ "$scenario" = offline ] || [ "$scenario" = check ]; then
  sed -i "s/^CONTAINER_ENV=.*/CONTAINER_ENV='LICHESS_ENABLED=false'/; s/^HEALTH_LOG_PATTERN=.*/HEALTH_LOG_PATTERN='Braveheart offline service ready'/" /etc/braveheart-governed/config.env
  # The seed image was released before images named a check, so the host holds its command.
  cat >>/etc/braveheart-governed/config.env <<'ENV'
CHECK_FALLBACK='{"sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa":"[\"python\",\"/opt/legacy_bot.py\",\"smoke\"]"}'
ENV
fi
export PATH="/fixture-bin:$PATH"
# python:3.12-slim installs Python in /usr/local.
test -x /usr/bin/python3 || ln -s /usr/local/bin/python3 /usr/bin/python3
# The adapter runs a check through the Docker Engine API, not the CLI.
/usr/bin/python3 -B /source/governed/fixture/backend.py serve &
tries=0
until [ -S /var/run/docker.sock ]; do
  tries=$((tries + 1))
  [ "$tries" -lt 100 ] || { echo "the Docker API stand-in did not start" >&2; exit 1; }
  sleep 0.05
done
exec /usr/bin/python3 -B /source/governed/fixture/rehearse.py "$scenario"
