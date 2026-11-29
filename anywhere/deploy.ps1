[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][ValidatePattern('^[a-z][a-z0-9-]{4,28}[a-z0-9]$')][string]$Project,
    [Parameter(Mandatory)][ValidatePattern('^[a-z][a-z0-9-]+$')][string]$Region,
    [Parameter(Mandatory)][ValidatePattern('^[a-z0-9-]+@[a-z0-9.-]+\.iam\.gserviceaccount\.com$')][string]$RuntimeAccount,
    [Parameter(Mandatory)][string]$FirebaseWebConfig,
    [Parameter(Mandatory)][ValidateLength(1,128)][string]$AllowedUid,
    [ValidatePattern('^[a-zA-Z0-9_-]+$')][string]$EnrollSecret = 'jarvis-enroll-secret',
    [ValidatePattern('^[1-9][0-9]*$')][string]$SecretVersion = '1'
)
$ErrorActionPreference = 'Stop'
$web = Get-Content -Raw -LiteralPath $FirebaseWebConfig | ConvertFrom-Json
if ($web.projectId -ne $Project -or -not $web.apiKey) {
    throw 'Use the public Firebase web app configuration for the selected project.'
}
if (-not $PSCmdlet.ShouldProcess("$Project / $Region", 'Build and deploy JARVIS Anywhere to Cloud Run')) { return }
$gcloud = (Get-Command gcloud -ErrorAction Stop).Source
$envFile = New-TemporaryFile
try {
    $data = @{
        GOOGLE_CLOUD_PROJECT = $Project
        JARVIS_ALLOWED_UID = $AllowedUid
        FIREBASE_WEB_CONFIG_JSON = (@{projectId = $Project; apiKey = $web.apiKey} | ConvertTo-Json -Compress)
    }
    $data | ConvertTo-Json -Compress | Set-Content -LiteralPath $envFile.FullName -Encoding Ascii
    $deployArgs = @(
        'run', 'deploy', 'jarvis-anywhere', "--project=$Project", "--region=$Region", "--source=$PSScriptRoot",
        "--service-account=$RuntimeAccount", '--allow-unauthenticated', '--port=8080', '--concurrency=20',
        '--max-instances=2', '--timeout=30', "--env-vars-file=$($envFile.FullName)",
        "--set-secrets=JARVIS_ENROLL_SECRET=$($EnrollSecret):$SecretVersion"
    )
    & $gcloud @deployArgs
    if ($LASTEXITCODE -ne 0) { throw 'Cloud Run deployment failed.' }
    & $gcloud run services describe jarvis-anywhere --project=$Project --region=$Region '--format=value(status.url)'
    if ($LASTEXITCODE -ne 0) { throw 'The service URL could not be read. Check Cloud Run.' }
}
finally {
    Remove-Item -LiteralPath $envFile.FullName -ErrorAction SilentlyContinue
}
