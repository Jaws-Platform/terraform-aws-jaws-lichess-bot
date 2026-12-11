# Braveheart governed EC2 host

This opt-in adapter implements the dedicated EC2 target contract in [JAWS Worker v0.1.0](https://github.com/Jaws-Platform/worker/blob/v0.1.0/docs/runtime.md#bind-a-dedicated-ec2-deployment-target). It uses the same graceful SIGINT and post-exit, zero-age PGN flush as the V1 bot, and calls the V1 PGN parser, outbox and ordered archive upload directly. It uses a digest in the record directory and the full immutable image URI in the metadata. The existing module still installs its V1 service as before.

## Dedicated host

Install Python 3.9 or later, an AWS CLI and a systemd-managed Docker Engine with awslogs dual logging on the dedicated Linux host. Use SSM Agent 3.3.2746.0 or later. Confirm EC2 and Systems Manager identify the same instance, EC2 has IMDSv2, and the worker binding points to that instance. Bind the isolated bot account and confirm the host role is the only runtime principal that can retrieve that account's token. Exclude competing hosts, boot reconcilers, timers that start containers, V1 release commands and manual Docker writers for this identity. Retain access to prior digests. [SSM Agent interpolation requirements](https://docs.aws.amazon.com/systems-manager/latest/userguide/documents.html)

From the reviewed source checkout, install both pinned files:

```sh
sudo install -d -o root -g root -m 0755 /opt/braveheart-governed/v1
sudo install -o root -g root -m 0644 \
  adapter.py ../files/container-records-sync.py /opt/braveheart-governed/v1/
sudo install -d -o root -g root -m 0700 /etc/braveheart-governed
```

Create `/etc/braveheart-governed/config.env` with mode 0600. The values below are fictional. The secret parameter grants belong to the host role. Give that role only the SSM Agent permissions it needs, read access to the exact ECR repository and token reference, access to the named CloudWatch log group, and access to the bot's versioned archive prefix. The deployment role uses its separate SSM permissions.

```sh
AWS_REGION='us-east-1'
INSTANCE_ID='i-0123456789abcdef0'
IMAGE_REPOSITORY='111111111111.dkr.ecr.us-east-1.amazonaws.com/lichess-bot'
BOT_NAME='ExampleDevBot'
SECRET_PARAMETERS='LICHESS_TOKEN=/example/dev/lichess-token'
CONTAINER_ENV=''
LOG_GROUP='/example/dev/lichess-bot'
RECORDS_BUCKET='example-dev-bot-records'
RECORDS_PREFIX='records/'
RECORDS_CONTAINER_PATH='/opt/lichess-bot/game_records'
STOP_SIGNAL='SIGINT'
STOP_POLL_SECONDS='5'
DRAIN_SECONDS='3300'
HEALTH_SECONDS='90'
HEALTH_LOG_PATTERN='awaiting challenges'
```

The JAWS bot image reads `LICHESS_TOKEN`. If the deployment configures `ENGINE_HASH_MB` or `ENGINE_MOVE_OVERHEAD_MS`, set those in `CONTAINER_ENV` and use the same values when measuring the image's effective engine settings. A live image must write records as UID/GID 1000 and use SIGINT to stop receiving challenges and finish active games. Live readiness requires `Welcome <BOT_NAME>!` and the configured readiness text. The helper checks the running container ID and full Docker image ID against the local receipt.

For an offline stage, set `LICHESS_ENABLED=false` in `CONTAINER_ENV` and set `HEALTH_LOG_PATTERN` to the image's offline readiness marker. With the Braveheart offline image the marker is `Braveheart offline service ready`. The adapter starts that container with network mode `none`. Resolve the stage's dedicated `LICHESS_TOKEN` reference with an inert value. The offline image never starts its Lichess client. The `offline-smoke.json` command takes the exact running image and attempt, reads the required secret again, and returns structured UCI, config and self-game evidence. The command refuses a live stage, changed revision, stale attempt, different digest or connected network.

Use a persistent encrypted filesystem for `/var/lib/braveheart-governed`. The directory holds the attempt journal, outbox, shipped pairs and the original PGNs. Retain the attempt journal with its receipts across host recovery. A systemd timer can run `/usr/bin/python3 /opt/braveheart-governed/v1/adapter.py sync-records` for the usual periodic upload. Each service change uses the final flush before releasing the old container name. The existing V1 timer calls a different entry point and should stay off this dedicated host.

The released Worker requires a stable predecessor on its first deployment. With an empty dedicated host and the selected seed image ready to pull, a host owner seeds it with `adapter.py initialize <attempt> <image@sha256:digest>` using the installed Python entry point above. Verify the stage's readiness and capture the resulting revision. Only the host owner can use this local initialization path.

## Pin the SSM bindings

Register `observe.json` and `apply.json` as account-owned Command documents. For an offline stage, also register `offline-smoke.json` and give its gate evaluator access only to that document on the enrolled offline instance. Each checks both installed file hashes before invocation. On a helper change, install the new version at its own path and review new document content and pins together. Keep the historic files and document versions usable until their bindings and pending attempts have been reconciled.

For each document, read back `GetDocument` at its exact account-owned ARN and numeric version. Compare its parsed JSON to the reviewed source. Use the SHA-256 `Hash` and `HashType` from `DescribeDocument` at that same version in the Worker bindings. The SHA-256 of a local JSON file is an artifact checksum. AWS returns the document hash used by `SendCommand`. [SendCommand API](https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_SendCommand.html)

Verify the deployment role trusts the enrolled project worker. Grant `ssm:SendCommand` on exactly the Observe ARN, Apply ARN and one EC2 instance ARN. Grant `ssm:GetCommandInvocation` in the target region as the released Worker does. Review the deployed role and its boundary and SCPs. Under the same role and session limits as Worker, verify access to each pinned document on the bound host, and denial for unapproved documents and other instances. Confirm the target, document version and return code in `GetCommandInvocation` and read the running digest, revision and attempt through Observe. Compare that receipt to the stage's pinned gate evidence.

## Failed changes and recovery

Apply acquires the host lock, checks the running predecessor, prepares the pinned candidate and retained predecessor, then journals the drain before sending SIGINT. It holds the Docker name until the predecessor exits and its final records flush succeeds. It records a fresh revision only after the expected container becomes ready. A health failure follows the same drain and final flush before restarting the retained digest. Automatic rollback records a new revision with a recovery attempt identifier and persists the outcome against the failed input attempt.

Apply runs as a systemd transient service so loss of the SSM waiter leaves the operation under systemd. If the helper itself stops mid-change, Observe reports uncertainty. Reissue the exact original `Attempt`, `ExpectedRevision` and `Image` through the pinned Apply document after checking the journal phase and host logs. Worker v0.1.0 holds an uncertain observation, so this reconciliation is an owner action. A durable drain phase can survive a lost signal acknowledgement. The helper waits for exit and preserves the pending journal. Use the bot logs and Docker events to resolve whether SIGINT reached the process. With evidence that delivery failed, the host owner can request one graceful drain and then reissue the same Apply. If delivery remains ambiguous, keep the target held until exit or fencing is established.

After a host reboot or unexpected exit with a terminal journal, Observe reports uncertainty if the recorded container is gone or stopped. Keep releases held while the host owner verifies the container identity and record state and restores service. A fresh dedicated replacement requires its own approved host binding and proof the prior identity has exited or is fenced.

For an intentional rollback from a healthy successor, submit a new attempt with the current revision and the retained digest. Verify a fresh revision, the restored image and the stage's gate. In a live stage, also confirm singleton identity ownership and the predecessor's archived records. Preserve both rollout and rollback records.

## Disposable Linux rehearsal

From the repository root, run the scenarios with a local Linux fixture image. It executes the reviewed document shell, checksum check, helper and V1 records code. The Docker API, AWS and systemd dispatch are simulated. Live stand-ins compete for one identity lock, respond to SIGINT and write the last PGN on exit. The offline stand-in exercises the network and secret safeguards and never acquires that identity.

```sh
for scenario in contract interrupted offline; do
  docker run --rm --init --network none --pull never \
    --mount "type=bind,source=$PWD/modules/container-instance,target=/source,readonly" \
    python:3.12-slim /bin/sh /source/governed/fixture/run.sh "$scenario"
done
```
