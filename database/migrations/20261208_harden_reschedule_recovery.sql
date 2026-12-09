-- Harden reschedule saga recovery with bounded retries and DB-backed recovery leases.
-- Apply once to an existing MediSlot database before deploying the updated worker.

ALTER TABLE reschedule_operations
    MODIFY COLUMN status ENUM(
        'INITIATED',
        'TARGET_RESERVED',
        'APPOINTMENT_UPDATED',
        'ORIGINAL_SLOT_RELEASED',
        'COMPENSATING',
        'RECOVERY_REQUIRED',
        'COMPLETED',
        'FAILED',
        'MANUAL_REVIEW'
    ) NOT NULL DEFAULT 'INITIATED',
    ADD COLUMN recovery_claim_token CHAR(36) NULL AFTER last_error,
    ADD COLUMN recovery_claimed_until DATETIME NULL AFTER recovery_claim_token,
    ADD KEY idx_reschedule_recovery_claim (
        status,
        updated_at,
        recovery_claimed_until
    );
