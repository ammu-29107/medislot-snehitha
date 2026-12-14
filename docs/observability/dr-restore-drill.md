# MediSlot M7 — Disaster-recovery restore drill record

This is a run record template, not evidence that a restore has already been performed.

## Preconditions
- Confirm a recent RDS automated backup exists.
- Confirm DynamoDB point-in-time recovery is enabled for every production table.
- Select an isolated restore target; never overwrite the active database or tables.
- Record the change/approval and start time.

## RDS restore
1. Record the latest restorable time:
   `aws rds describe-db-instances --db-instance-identifier medislot-dev-mysql --region us-east-1`
2. Restore to a separate DB instance using the approved recovery point.
3. Wait until the restored instance is available.
4. Run schema, connectivity, and read-only data-integrity checks.
5. Record the restore endpoint and stop time.
6. Delete the temporary restore only after evidence is saved and approval is received.

## DynamoDB restore
1. Confirm PITR status for each table with `aws dynamodb describe-continuous-backups`.
2. Restore one selected table to a new table name in the isolated environment.
3. Verify key schema, indexes, item counts, and representative records.
4. Record start/end times and validation results.
5. Delete the temporary restored table only after evidence is saved.

## Results
- RDS restore start / finish:
- RDS measured restore time:
- DynamoDB restore start / finish:
- DynamoDB measured restore time:
- Data validation:
- Issues:
- Corrective actions:
- Evidence links:
- Operator / reviewer:
