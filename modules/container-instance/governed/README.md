# Braveheart governed EC2 host

This opt-in adapter began as the dedicated EC2 target contract in [JAWS Worker v0.1.0](https://github.com/Jaws-Platform/worker/blob/v0.1.0/docs/runtime.md#bind-a-dedicated-ec2-deployment-target). It uses the same graceful SIGINT and post-exit, zero-age PGN flush as the V1 bot, and calls the V1 PGN parser, outbox and ordered archive upload directly. It uses a digest in the record directory and the full immutable image URI in the metadata. The existing module still installs its V1 service as before.

Version 3 adds what a Beacon release engine needs: [running time and attempt outcomes](#what-observe-reports), the `stopped` state and a [restore mode](#deploy-and-restore). No released Worker uses it yet.

## Dedicated host

Install Python 3.9 or later, an AWS CLI and a systemd-managed Docker Engine with awslogs dual logging on the dedicated Linux host. Use SSM Agent 3.3.2746.0 or later. Confirm EC2 and Systems Manager identify the same instance, EC2 has IMDSv2, and the worker binding points to that instance. Bind the isolated bot account and confirm the host role is the only runtime principal that can retrieve that account's token. Exclude competing hosts, boot reconcilers, timers that start containers, V1 release commands and manual Docker writers for this identity. Retain access to prior digests. [SSM Agent interpolation requirements](https://docs.aws.amazon.com/systems-manager/latest/userguide/documents.html)

From the reviewed source checkout, install both pinned files:

```sh
sudo install -d -o root -g root -m 0755 /opt/braveheart-governed/v3
sudo install -o root -g root -m 0644 \
  adapter.py ../files/container-records-sync.py /opt/braveheart-governed/v3/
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
DRAIN_SECONDS='7200'
HEALTH_SECONDS='90'
HEALTH_LOG_PATTERN='awaiting challenges'
CHECK_SECONDS='45'
CHECK_FALLBACK=''
```

`DRAIN_SECONDS` is how long a change waits for the bot to finish its games. Choose it for the longest game the bot accepts. The Apply document stops waiting after one hour, and the change continues on the host.

`CHECK_SECONDS` and `CHECK_FALLBACK` are optional and apply to an offline stage. See [Image check](#image-check). Names that begin with `JAWS_` belong to the platform. The adapter refuses them in `CONTAINER_ENV` and `SECRET_PARAMETERS`, so host configuration cannot put a deployed image into its build fixtures.

The JAWS bot image reads `LICHESS_TOKEN`. If the deployment configures `ENGINE_HASH_MB` or `ENGINE_MOVE_OVERHEAD_MS`, set those in `CONTAINER_ENV` and use the same values when measuring the image's effective engine settings. A live image must write records as UID/GID 1000 and use SIGINT to stop receiving challenges and finish active games. Live readiness requires `Welcome <BOT_NAME>!` and the configured readiness text. The helper checks the running container ID and full Docker image ID against the local receipt.

For an offline stage, set `LICHESS_ENABLED=false` in `CONTAINER_ENV` and set `HEALTH_LOG_PATTERN` to the image's offline readiness marker. With the Braveheart offline image the marker is `Braveheart offline service ready`. The adapter starts that container with network mode `none`. Resolve the stage's dedicated `LICHESS_TOKEN` reference with an inert value. The offline image never starts its Lichess client.

Use a persistent encrypted filesystem for `/var/lib/braveheart-governed`. The directory holds the attempt journal, outbox, shipped pairs and the original PGNs. Retain the attempt journal with its receipts across host recovery. A systemd timer can run `/usr/bin/python3 /opt/braveheart-governed/v3/adapter.py sync-records` for the usual periodic upload. Each service change uses the final flush before releasing the old container name. The existing V1 timer calls a different entry point and should stay off this dedicated host.

The released Worker requires a stable predecessor on its first deployment. With an empty dedicated host and the selected seed image ready to pull, a host owner seeds it with `adapter.py initialize <attempt> <image@sha256:digest>` using the installed Python entry point above. Verify the stage's readiness and capture the resulting revision. Only the host owner can use this local initialization path.

## Image check

On an offline stage the adapter runs the check that the image names in its `io.github.jaws-platform.check.v1` label. It knows nothing about the workload. The [image check specification](https://github.com/Jaws-Platform/contract/blob/v0.19.0/docs/image-check.md) defines the label, the limits and the result, and `fixture/labels.json` is a copy of its label vectors.

The `offline-smoke.json` command takes the exact running image and attempt and reads the required secret again. It then executes the image's command in the running container with `JAWS_CHECK=stage`, as the container's own user. Exit code 0 passes. The command refuses a live stage, changed revision, stale attempt, different digest or connected network.

- **Report.** The command prints one JSON line with `state`, `outcome`, `attempt`, `image`, `revision`, `network_mode`, `details` and `check`. `outcome` is `pass` only when the check passed. Otherwise it is `fail`, and the command exits with a failure after printing the report. `check` is the stage form of the specification's result, with `command_source` set to `label` or `host_fallback`.
- **Output.** The adapter reads at most 6,144 bytes of standard output and discards the rest. One JSON object is kept as `details`, as written, while the report stays within 7,680 bytes. Otherwise `details` is null and `check.details_sha256` covers the bytes that were read. An object nested more deeply than the host's Python can read is also left out. Output never changes the verdict. Standard error is not read.
- **Time limit.** `CHECK_SECONDS` is 45 by default. The adapter accepts 45 to 55, because the Worker waits 65 seconds for the whole command. On a timeout it reports `timeout` and kills the check's process group. It finds that process through the Docker Engine API at `/var/run/docker.sock` and signals it only when Docker lists it in the container. If the check is still running after that, the command holds without a report.
- **Before a deploy.** On an offline stage, Apply reads the candidate's label after the pull. A missing or malformed label fails the attempt while the predecessor keeps running. A live stage reads no label and runs no check.
- **Repeats.** The Worker runs the command again on a retry and before the next deploy, so a check must be repeatable.

An image released before it had a label can use a command from the host. `CHECK_FALLBACK` is a JSON object from the digest in the image reference to a value written as a label value:

```sh
CHECK_FALLBACK='{"sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef":"[\"python\",\"/opt/beacon_bot.py\",\"smoke\"]"}'
```

The adapter uses an entry only when the image has no label. A label that is present but malformed always fails. List every unlabeled image that is running or that the host may be rolled back to. An invalid list holds every operation, so run Observe after editing it. Remove an entry, or the whole value, to end the fallback.

## What Observe reports

Observe prints one JSON object and succeeds in every state:

| Member | Meaning |
| --- | --- |
| `state` | One of the states below |
| `revision`, `attempt`, `image` | What the host runs, or last ran. Empty when `busy` or `uncertain` |
| `running_seconds` | How long the container's main process has run, when `ready`. Otherwise null. It comes from the kernel's clock since boot, so correcting the host's clock does not change it. It starts again after a restart |
| `outcome` | What became of the attempt named in the request: `ready`, `rejected`, `failed`, `rolled-back`, `open` while it is unfinished, or `unknown`. Null only when `busy` or when the journal could not be read |

| State | Meaning |
| --- | --- |
| `ready` | The recorded container runs |
| `busy` | Another operation holds the host |
| `stopped` | Nothing runs, and the host knows what ran last. The recorded container has exited, for example after a crash or a reboot, or a change ended with nothing running |
| `uncertain` | Anything else: an unfinished attempt, a container that differs from the record, or a recorded container that was removed by hand |

## Deploy and restore

Apply takes `Attempt`, `ExpectedRevision`, `Image` and `Mode`. It starts from `ready` or `stopped`, and only over the revision it was given. The mode belongs to the attempt: sending the attempt again with the other mode is refused.

- **`deploy`** replaces what runs with a new image. If that image is not ready, the host goes back to the image it was running. If the host was stopped, it stays stopped, because starting it again needs a decision.
- **`restore`** goes back to an image that ran before, after something later rejected the current one. If that image is not ready, the host stops. It never starts the rejected image again. A restore uses the image on the host and pulls it only when it is missing. It does not need a check label.

| What went wrong | Receipt | The host afterwards |
| --- | --- | --- |
| The revision differs from the one given | `rejected` | Unchanged |
| Preparation failed: a secret, the pull, or no usable check | `failed` | Unchanged |
| A deploy's image was not ready | `rolled-back` | `ready` on the previous image, with a new revision and the attempt `rollback-ATTEMPT` |
| The same, and the previous image was not ready either | `failed` | `stopped` |
| The same, and the host was stopped before | `failed` | `stopped` |
| A restore's image was not ready | `failed` | `stopped` |

After a change that ends with nothing running, Observe names the last container's revision and the attempt that ended this way. Its image is the last one that was ready, after a deploy, or the requested one, after a restore. It never names a deploy's image that was not ready. **It is not a verdict on that image:** an image can be ready once and crash later, so a release engine keeps its own record of the last good one.

## Move from version 2

Install version 3 at its own path beside version 2, and register new versions of all three documents. Both share the journal, the records and `config.env`.

- **Worker.** Do not bind version 3's Observe to Worker v0.10.0 or earlier. It refuses a report with members it does not know. Version 3's Apply also requires `Mode`, which those Workers do not send.
- **Open attempts.** Finish an attempt with the version that began it. Version 2 refuses to finish a restore, or a deploy from a stopped host, because it would start an image that must stay off. Version 3 finishes what version 2 began, as a deploy.
- **Going back.** Version 2 reports a `stopped` host as `uncertain` and refuses to change it. Bring the host to `ready` with version 3 first.
- **From version 1.** All of this holds for a host that goes from version 1 straight to version 3.

## Move from version 1

Version 1 ran one fixed command and checked chess fields in its output. Install version 2 at its own path beside version 1, and register new versions of all three documents. Both versions share the journal, the records and `config.env`, and version 1 ignores the new settings. Before the first check under version 2, write `CHECK_FALLBACK` for the unlabeled images. Keep the version 1 files and document versions until no binding or pending attempt uses them, because a rollback of the Worker needs them. A live stage gains nothing from version 2 and can stay on version 1.

## Pin the SSM bindings

Register `observe.json` and `apply.json` as account-owned Command documents. For an offline stage, also register `offline-smoke.json` and give its gate evaluator access only to that document on the enrolled offline instance. Each checks both installed file hashes before invocation. On a helper change, install the new version at its own path and review new document content and pins together. Keep the historic files and document versions usable until their bindings and pending attempts have been reconciled.

For each document, read back `GetDocument` at its exact account-owned ARN and numeric version. Compare its parsed JSON to the reviewed source. Use the SHA-256 `Hash` and `HashType` from `DescribeDocument` at that same version in the Worker bindings. The SHA-256 of a local JSON file is an artifact checksum. AWS returns the document hash used by `SendCommand`. [SendCommand API](https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_SendCommand.html)

Verify the deployment role trusts the enrolled project worker. Grant `ssm:SendCommand` on exactly the Observe ARN, Apply ARN and one EC2 instance ARN. Grant `ssm:GetCommandInvocation` in the target region as the released Worker does. Review the deployed role and its boundary and SCPs. Under the same role and session limits as Worker, verify access to each pinned document on the bound host, and denial for unapproved documents and other instances. Confirm the target, document version and return code in `GetCommandInvocation` and read the running digest, revision and attempt through Observe. Compare that receipt to the stage's pinned gate evidence.

## Failed changes and recovery

Apply acquires the host lock, checks the running predecessor, prepares the pinned candidate and retained predecessor, then journals the drain before sending SIGINT. It holds the Docker name until the predecessor exits and its final records flush succeeds. It records a fresh revision only after the expected container becomes ready. A health failure follows the same drain and final flush before restarting the retained digest. An automatic rollback records a new revision with a recovery attempt identifier and persists the outcome against the failed input attempt.

Apply runs as a systemd transient service so loss of the SSM waiter leaves the operation under systemd. If the helper itself stops mid-change, Observe reports uncertainty. Reissue the exact original `Attempt`, `ExpectedRevision`, `Image` and `Mode` through the pinned Apply document after checking the journal phase and host logs. With Worker v0.10.0 and earlier this reconciliation is an owner action, because they hold an uncertain observation. A durable drain phase can survive a lost signal acknowledgement. The helper waits for exit and preserves the pending journal. Use the bot logs and Docker events to resolve whether SIGINT reached the process. With evidence that delivery failed, the host owner can request one graceful drain and then reissue the same Apply. If delivery remains ambiguous, keep the target held until exit or fencing is established.

After a crash or a reboot, Observe reports `stopped`, and Apply can replace the stopped container. It uploads the finished games first and never signals a container that has already exited. A game that was cut off has no result, so its record stays on the host and is not uploaded. No boot service starts the bot again.

If Observe reports `uncertain` and no attempt is open, the host needs its owner. Either a container was removed, replaced or changed by hand, or the host is empty: an initialization failed, or version 1 or 2 ended a failed rollback with nothing running. Initialize an empty host again. Otherwise keep releases held while the owner verifies the container identity and the records. A fresh dedicated replacement requires its own approved host binding and proof the prior identity has exited or is fenced.

For an intentional rollback from a healthy successor, submit a new attempt with the current revision, the retained digest and `Mode` set to `restore`. Verify a fresh revision, the restored image and the stage's gate. In a live stage, also confirm singleton identity ownership and the predecessor's archived records. Preserve both rollout and rollback records.

## Disposable Linux rehearsal

From the repository root, run the scenarios with a local Linux fixture image. It executes the reviewed document shell, checksum check, helper and V1 records code. The Docker API, AWS and systemd dispatch are simulated. Live stand-ins compete for one identity lock, respond to SIGINT and write the last PGN on exit. The offline stand-in exercises the network and secret safeguards and never acquires that identity. The `check` scenario runs each check as a real process through a stand-in for the Docker Engine API. It covers the label and the host fallback, images that Apply refuses before the drain, a failed check, output at and past the limit, and a check that outlives its time limit. That last case waits the full 45 seconds. The `recover` scenario kills the bot in the middle of a game, deploys over it, and restores an image that is not ready.

```sh
for scenario in contract interrupted offline check recover; do
  docker run --rm --init --network none --pull never \
    --mount "type=bind,source=$PWD/modules/container-instance,target=/source,readonly" \
    python:3.12-slim /bin/sh /source/governed/fixture/run.sh "$scenario"
done
```
