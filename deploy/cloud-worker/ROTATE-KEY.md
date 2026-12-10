# Rotate the home worker's AWS access key

**Next rotation: 2027-03-09**, then every 90 days. The stack sends a reminder e-mail one week
before (EventBridge Scheduler `KeyRotationReminder`, first on 2027-03-02, then every 90 days).
After each rotation, write the new date here.

| Rotation | Date | By |
|---|---|---|
| Key created | 2026-12-09 | stack deploy |

The worker is the IAM user of the stack (output `WorkerUserName`). An IAM user can hold two
access keys. This procedure uses that: the new key works before the old key stops, so no job
is lost. Duration: about 15 minutes, then a check after 7 days.

Rules:

- Do not print a secret. The new key goes from the AWS CLI through SSH directly into a file
  with mode 0600; `rotate-env.sh` reads it and deletes it.
- Use the operator's profile (`roman`), never the worker key, for these steps.
- `$J` and the host below are the SSH settings from `deploy/local.env` (`RP_JUMP`,
  `RP_HOSTKEY_ALIAS`, `RP_USER`, `RP_API_HOST`). Root steps on the C240 need `sudo`.

## 1. Check that the user has only one key

```sh
. deploy/local.env
A="aws --profile roman --region us-east-1"
WU=$($A cloudformation describe-stacks --stack-name roman-sky \
     --query "Stacks[0].Outputs[?OutputKey=='WorkerUserName'].OutputValue" --output text)
$A iam list-access-keys --user-name "$WU" --query "AccessKeyMetadata[].[AccessKeyId,Status,CreateDate]" --output table
```

Exactly one key must be listed, with status `Active`. Write down its ID (the "old key"); an
access key ID is not a secret. If two keys are listed, stop: an earlier rotation is not
finished. Find out which key the C240 uses
(`sudo grep -c <id> /etc/roman/cloud-worker.env` gives 1 for the key in use), and finish
step 6 for the other key first.

## 2. Create the new key and send it to the C240

```sh
J="-o BatchMode=yes -J $RP_JUMP -o HostKeyAlias=$RP_HOSTKEY_ALIAS"
$A iam create-access-key --user-name "$WU" \
    --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text \
  | ssh $J "$RP_USER@$RP_API_HOST" 'umask 077; cat > ~/.roman-new-worker-key'
```

## 3. Put the new key in place and restart the worker

Copy `rotate-env.sh` to the C240 if it is not there, then on the C240:

```sh
sudo sh rotate-env.sh ~/.roman-new-worker-key
sudo systemctl restart roman-cloud-worker
```

`rotate-env.sh` replaces only the two key lines of `/etc/roman/cloud-worker.env`, keeps the
previous file as `/etc/roman/cloud-worker.env.prev` (mode 0600), and deletes the input file.

## 4. Check the worker with the new key

1. The worker log shows `waiting for jobs` and no warning for 2 minutes (heartbeats run every
   60 s; a failed heartbeat writes a warning):
   `sudo journalctl -u roman-cloud-worker --since -3min -o cat`
2. One job end to end, from the Mac:
   `uv run python deploy/cloud-worker/e2e_job.py` (exit code 0, files in S3).
3. The new key shows a recent "last used" time:
   `$A iam get-access-key-last-used --access-key-id <new id>`

If a check fails: put the old file back
(`sudo cp -p /etc/roman/cloud-worker.env.prev /etc/roman/cloud-worker.env`), restart the
worker, and deactivate the new key instead.

## 5. Deactivate the old key

```sh
$A iam update-access-key --user-name "$WU" --access-key-id <old id> --status Inactive
```

An inactive key can be activated again for 7 days if something still needs it.

## 6. After 7 days: delete the old key

```sh
$A iam get-access-key-last-used --access-key-id <old id>   # no use after step 5
$A iam delete-access-key --user-name "$WU" --access-key-id <old id>
```

On the C240: `sudo shred -u /etc/roman/cloud-worker.env.prev`.
Then write the date in the table at the top, and the next rotation date (+90 days).
