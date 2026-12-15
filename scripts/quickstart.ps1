$ErrorActionPreference = 'Stop'
Push-Location (Join-Path $PSScriptRoot '..')
$previousBindHost = $env:BIND_HOST
try {
    Get-Command git, python, docker -ErrorAction Stop | Out-Null
    docker compose version | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Docker Compose is required.' }

    if (-not (Test-Path -LiteralPath '.env')) {
        $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
        try {
            $template = [IO.File]::ReadAllText((Join-Path $PWD '.env.example')).TrimEnd()
            $lines = foreach ($name in 'JENKINS_ADMIN_PASSWORD', 'BOOTSTRAP_ADMIN_PASSWORD') {
                $bytes = New-Object byte[] 32
                $rng.GetBytes($bytes)
                $password = [BitConverter]::ToString($bytes).Replace('-', '').ToLowerInvariant()
                "$name=$password"
            }
            $content = [Text.Encoding]::UTF8.GetBytes($template + "`n" + ($lines -join "`n") + "`n")
            $path = Join-Path $PWD '.env'
            try {
                $stream = [IO.File]::Open($path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
            } catch [IO.IOException] {
                if (-not (Test-Path -LiteralPath '.env' -PathType Leaf)) { throw }
                $stream = $null
            }
            if ($null -ne $stream) {
                try { $stream.Write($content, 0, $content.Length) }
                finally { $stream.Dispose() }
                icacls $path /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null
                if ($LASTEXITCODE -ne 0) { throw 'Failed to restrict .env permissions.' }
            }
        } finally { $rng.Dispose() }
    }

    python scripts/init_demo_repo.py
    if ($LASTEXITCODE -ne 0) { throw 'Demo repository initialization failed.' }
    $env:BIND_HOST = '127.0.0.1'
    docker compose up -d --no-recreate frontend backend jenkins-controller jenkins-agent-untrusted
    if ($LASTEXITCODE -ne 0) { throw 'Docker Compose startup failed.' }

    Write-Output 'Default URLs (adjust for custom ports):'
    Write-Output 'http://127.0.0.1:15173' 'http://127.0.0.1:18000/docs' 'http://127.0.0.1:18080'
} finally {
    $env:BIND_HOST = $previousBindHost
    Pop-Location
}
