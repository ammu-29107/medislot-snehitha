# MediSlot M6 update patch

This is an overlay patch for the existing `feature/milestone-6` repository. It intentionally does not contain `.git`, so it cannot replace your branch history.

## Apply safely (Windows PowerShell)

```powershell
$Repo = "C:\path\to\medislot-snehitha"
$Patch = "C:\path\to\MediSlot-M6-Update-Patch.zip"
$Backup = "$Repo-backup-before-m6-$(Get-Date -Format yyyyMMdd-HHmmss)"

# First inspect your current branch and local changes.
git -C $Repo branch --show-current
git -C $Repo status --short

# Back up the complete working folder, including .git.
Copy-Item -Path $Repo -Destination $Backup -Recurse

# Apply the overlay. This overwrites only files included in this patch.
Expand-Archive -LiteralPath $Patch -DestinationPath $Repo -Force

Set-Location $Repo
py -m compileall -q src dashboard tests
git diff --check
```

Install project dependencies in your project virtual environment before the full test suite:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
py -m pip install -r src\appointments\api\requirements.txt
py -m pip install -r src\appointments\reschedule_worker\requirements.txt
py -m pip install -r src\appointments\m6_processor\requirements.txt
py -m pip install -r dashboard\requirements.txt
py -m pip install pytest cfn-lint
py -m pytest -q
cfn-lint cloudformation\network.yaml cloudformation\data.yaml cloudformation\auth.yaml cloudformation\doctor.yaml cloudformation\patient.yaml cloudformation\dashboard.yaml cloudformation\appointments.yaml
```

Provision the M6 SSM business-rule values:

```powershell
.\scripts\m6-provision-parameters.ps1 -ProjectName medislot -Environment dev -Region us-east-1
```

Review all diffs before committing. The existing workflow deploys feature-branch pushes to the configured dev environment, so verify `config.json`, AWS identity, region, and stack names before pushing:

```powershell
git status --short
git diff --stat
git diff
git add .
git commit -m "M6: complete reschedule waitlist notifications and dashboards"
git push origin feature/milestone-6
```

Do not delete/recreate the data stack. Take an RDS snapshot before applying the schema migration. Read `docs/M6-INTEGRATION-GUIDE.md` and `docs/M6-TEST-PLAN.md` before deployment.

## What this patch includes

- Reschedule saga API/worker, idempotent migration, stale-operation recovery and target-slot discovery.
- FIFO waitlist, exclusive hold/accept/decline/expiry paths, patient cap checks and dashboard queue/offer display.
- EventBridge/SQS/SNS processor, notification dispatch log leases, deterministic reminder outbox events and no-show sweeper.
- Required private VPC endpoints for Step Functions and CloudWatch metrics; no NAT Gateway is added.
- Patient dashboard slot selector and reschedule-operation status page.
- Tests, API/concurrency/design documentation, M6 test plan and official M7 readiness checklist.

The archive is source code only. It does not deploy AWS resources or prove live integration scenarios. Run the test/deployment gates in the included guides.
