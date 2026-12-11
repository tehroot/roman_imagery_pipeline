# AWS deploy (Phase 1b, not done yet)

Design: `docs/cloud-design.md`. Template: `infra/template.yaml` (CloudFormation
with the SAM transform; the AWS CLI deploys it, no other tool). Region us-east-1.

Each step that creates or changes AWS resources needs the user's go. Review the
change set before you execute it.

## 1. Package and review

```bash
REGION=us-east-1
STACK=roman-sky
ART=<an existing private S3 bucket for deploy artifacts>
python3 infra/build_lambda.py      # build/lambda-api.zip (reproducible; CI builds the same bytes)
aws cloudformation package --region $REGION --template-file infra/template.yaml \
    --s3-bucket $ART --output-template-file /tmp/roman-packaged.yaml
aws cloudformation deploy --region $REGION --stack-name $STACK --template-file /tmp/roman-packaged.yaml \
    --capabilities CAPABILITY_IAM CAPABILITY_AUTO_EXPAND --no-execute-changeset \
    --parameter-overrides CognitoDomainPrefix=<unique-prefix> BudgetEmail=<e-mail> MonthlyBudgetUsd=30
# The command prints the change set name: read it, then execute it.
aws cloudformation describe-change-set --region $REGION --stack-name $STACK --change-set-name <name>
aws cloudformation execute-change-set --region $REGION --stack-name $STACK --change-set-name <name>
aws cloudformation describe-stacks --region $REGION --stack-name $STACK --query 'Stacks[0].Outputs'
```

A new account can get "Your account must be verified before you can add new CloudFront
resources" (AWS Support case: Account and billing > Account). Until then, deploy with
`EnableCloudFront=false`: everything except CloudFront is created, and the API is reached at
the `ApiUrl` output. After the verification, update with `EnableCloudFront=true`.

Then deploy again with `CallbackUrls=<SiteUrl output>,http://localhost:5173/`
(the first deploy cannot know the CloudFront domain: circular reference).

## 2. Members

```bash
POOL=<UserPoolId output>
aws cognito-idp admin-create-user --user-pool-id $POOL --username <email> \
    --user-attributes Name=email,Value=<email> Name=email_verified,Value=true
aws cognito-idp admin-add-user-to-group --user-pool-id $POOL --username <email> --group-name members
```

Cognito sends the invitation with a temporary password. Remove a member with
`admin-remove-user-from-group` (keeps the account) or `admin-delete-user`.

## 3. Home worker

1. Access key for the worker user (output `WorkerUserName`):
   `aws iam create-access-key --user-name <WorkerUserName>`. Put it only on the
   C240, in `~/.config/roman-cloud-worker.env` (mode 600):

   ```
   AWS_ACCESS_KEY_ID=...
   AWS_SECRET_ACCESS_KEY=...
   AWS_REGION=us-east-1
   ROMAN_JOBS_TABLE=<JobsTableName output>
   ROMAN_BUCKET=<BucketName output>
   ```

2. Firewall (user's approval, network changelog): the C240 needs HTTPS egress to
   DynamoDB us-east-1: a urljson alias with the published `DYNAMODB` prefixes (like the S3
   one), TCP 443, source the C240 only. S3 us-east-1 is already allowed (MAST downloads).
3. Test in the foreground: `rp cloud-worker --name c240`, then submit a job.
4. Service (user's go): `deploy/cloud-worker/roman-cloud-worker.service`.

## 4. Site

The sky-map build goes to `site/` with exactly the two syncs of
`.github/workflows/skymap-release.yml`; never a plain `s3 sync --delete` over `site/`:
`site/data/*.json` holds the footprint data, which is not in the build.

```bash
aws s3 sync dist/assets s3://<bucket>/site/assets --cache-control "public,max-age=31536000,immutable"
aws s3 sync dist s3://<bucket>/site --delete --exclude "assets/*" --exclude "data/*.json" \
    --include "data/sky/*" --cache-control no-cache
aws cloudfront create-invalidation --distribution-id <id> --paths "/*"
```

The deploy role of section 5 also denies writes and deletes of the footprint files. The app needs the Cognito values (pool, client id, login domain)
for its login (Phase 1c).

## 4a. Custom domain (DNS at Cloudflare)

Names (example): site `roman.<domain>`, login `auth.roman.<domain>`. Cloudflare
records are DNS only (grey cloud): CloudFront is the CDN.

1. Certificate in **us-east-1** for both names:
   `aws acm request-certificate --region us-east-1 --domain-name roman.<domain>
   --subject-alternative-names auth.roman.<domain> --validation-method DNS`.
   Add the two validation CNAMEs from `aws acm describe-certificate` in Cloudflare;
   wait for `ISSUED` (a pending request expires after 72 h). A CAA record in the zone
   must allow `amazon.com` (the zone had none on 2026-12-09).
2. Deploy with `SiteDomain=roman.<domain>` and `CertificateArn=<arn>`. Cloudflare:
   CNAME `roman` -> output `CloudFrontDomain`.
3. When `roman.<domain>` resolves: deploy again with `AuthDomain=auth.roman.<domain>`
   and `CallbackUrls=https://roman.<domain>/,http://localhost:5173/`. Cloudflare: CNAME
   `auth.roman` -> output `AuthCnameTarget`. (Cognito refuses a login domain whose
   parent does not resolve to an IP address.)

## 5. GitHub Actions access (stack roman-sky-cicd, after roman-sky)

`infra/cicd.yaml`: GitHub OIDC provider and two roles. Only jobs of the repository
that run in the GitHub environment `aws-production` can assume them.

The repository uses GitHub's immutable subject claims, so the token's `sub` is
`repo:<owner>@<owner id>/<repo>@<repo id>:environment:aws-production`. The parameter
`GitHubRepo` holds the `<owner>@<id>/<repo>@<id>` part (read it from
`gh api repos/<owner>/<repo>/actions/oidc/customization/sub`, field `sub_claim_prefix`).
A name-only `sub` does not match, and every assume fails. If the account already has an
OIDC provider for `token.actions.githubusercontent.com`, pass `CreateOidcProvider=false`.

| Role (output) | What a workflow may do |
|---|---|
| `SiteDeployRoleArn` | Write/delete under `site/` of the data bucket, invalidate this distribution |
| `StackChangeSetRoleArn` | Upload to the artifact bucket, create change sets for `roman-sky`. Execute, create/update/delete stack and all IAM actions are denied: an admin reviews and executes (`execute-change-set` with the SSO login) |

```bash
aws cloudformation create-change-set --stack-name roman-sky-cicd --change-set-name <name> \
    --change-set-type CREATE --template-body file://infra/cicd.yaml --capabilities CAPABILITY_IAM \
    --parameters ParameterKey=DataBucketName,ParameterValue=<BucketName output> \
                 ParameterKey=DistributionId,ParameterValue=<DistributionId output>
```

In GitHub: create the environment `aws-production` (Settings > Environments) with its
deployment branch and tag rules (for example `main` and `skymap-v*`), and required
reviewers if wanted. Store the two role ARNs as environment secrets, not variables:
the repository is public and secrets are masked in the logs (they contain the account ID).

## 6. Backend CI and releases (GitHub Actions)

- `backend-ci.yml`: on pushes and PRs that touch `src/`, `tests/`, `infra/`, `pyproject.toml`,
  `uv.lock`: locked install, ruff (errors), pytest, the Lambda zip imports with boto3 only,
  cfn-lint 1.62.0 and cfn-guard 3.4.0 (WA Security Pillar, rules 1.0.2; downloads checked by SHA-256).
- `backend-release.yml`: on a `backend-v*` tag: CI, then `lambda-api.zip`, both templates and
  `SHA256SUMS` as a GitHub Release. Then, only when the repository variable `BACKEND_DEPLOY` is
  `true`, a job in the environment `aws-production` creates a change set for `roman-sky` from
  exactly the released zip (existing parameters kept). It never executes: review it, then
  `aws cloudformation execute-change-set --stack-name roman-sky --change-set-name <name> --profile roman`.
  The first deploy of the stack is made by hand (sections 1 to 4a).
- Environment `aws-production` secrets for this job: `AWS_STACK_CHANGESET_ROLE_ARN`
  (output `StackChangeSetRoleArn` of `roman-sky-cicd`) and `AWS_ARTIFACT_BUCKET`
  (`roman-sky-artifacts-<account>`). The environment's tag rules must allow `backend-v*`.

## Remove

Empty the bucket, then `aws cloudformation delete-stack --stack-name $STACK`.
Delete the worker access key first (`aws iam delete-access-key`). The deletion
fails while the bucket holds objects.
