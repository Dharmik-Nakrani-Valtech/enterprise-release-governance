# Deployment integration point

`production-gate.yml` (job `deploy`) calls `deploy/deploy.sh <production_sha>` **after**:

1. the `gate` job passed (release proof, UAT, registry history, approvers, traceability),
2. the `production` environment's required reviewers approved,
3. the checked-out commit was confirmed to be exactly the gated SHA and to be on `main`,
4. the release was re-validated against the **current** UAT registry on `main`
   (catches approvals that expired or were revoked while the deployment waited for approval).

`deploy.sh` is intentionally **not shipped**: until it exists, the deploy job fails closed with
`deploy/deploy.sh not found`. Copy `deploy.sh.example`, wire in your tooling (Helm, Terraform,
Octopus, Argo CD, ...) and keep the contract below.

## Contract

| Rule | Why |
|---|---|
| Deploy exactly the SHA passed as `$1`, never a branch name | The gate approved that SHA only |
| Exit non-zero on any failure | The workflow records `PRODUCTION_DEPLOYMENT FAILURE` and no traceability "complete" record is written |
| Be idempotent: re-running for the same SHA must be safe | Re-runs after an interrupted job are the standard recovery |
| Never print credentials; read them from the environment's secrets | Logs are retained with the audit artifacts |
| Rollback = redeploy a previous SHA through `workflow_dispatch` (`production_ref`) | The previous SHA is re-verified by the gate before it is deployed again |
