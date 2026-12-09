-- Add a distinct lifecycle state for an unbooked slot whose time has passed.
-- Apply once to the existing MediSlot MySQL database before deploying the updated
-- slot-maintenance Lambda.
ALTER TABLE slots
    MODIFY COLUMN status ENUM(
        'OPEN',
        'BLOCKED',
        'CANCELLED',
        'PASSED',
        'COMPLETED'
    ) NOT NULL DEFAULT 'OPEN';
