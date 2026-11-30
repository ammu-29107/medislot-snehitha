param(
    [string]$ProjectName = "medislot",
    [string]$Environment = "dev",
    [string]$Region = "us-east-1"
)
$ErrorActionPreference = "Stop"
$parameters = @{
    "waitlist/hold_minutes" = "15"
    "waitlist/max_active_per_patient" = "5"
    "reschedule/cutoff_hours" = "6"
    "reschedule/max_attempts" = "2"
    "reminders/first_hours" = "24"
    "reminders/second_hours" = "2"
    "appointments/no_show_grace_minutes" = "30"
}
foreach ($entry in $parameters.GetEnumerator()) {
    $name = "/$ProjectName/$Environment/$($entry.Key)"
    Write-Host "Applying $name"
    aws ssm put-parameter --name $name --type String --value $entry.Value --overwrite --region $Region | Out-Null
}
Write-Host "M6 business-rule parameters provisioned."
