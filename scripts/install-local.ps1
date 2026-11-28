[CmdletBinding()]
param([switch] $RegisterMcp)

$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $false
$projectRoot = Split-Path -Parent $PSScriptRoot
$constraints = Join-Path ([IO.Path]::GetTempPath()) ("lma-constraints-" + [guid]::NewGuid() + ".txt")

function Invoke-Checked {
    param([string] $Executable, [string[]] $CommandArguments)
    & $Executable @CommandArguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Executable returned $LASTEXITCODE."
    }
}

Push-Location -LiteralPath $projectRoot
try {
    Invoke-Checked uv @("sync", "--locked")
    $basePython = (Invoke-Checked uv @("run", "--locked", "python", "-c", "import sys; print(sys._base_executable)")).Trim()
    $version = (Invoke-Checked uv @("run", "--locked", "lma", "--version")).Trim()
    $dist = Join-Path $projectRoot "dist"
    $wheel = Join-Path $dist "lost_media_agent-$version-py3-none-any.whl"
    $skill = Join-Path $dist "lost-media-investigation.skill"

    Invoke-Checked uv @("run", "--locked", "lma", "tool", "docs", "--output",
        "skills/lost-media-investigation/references/tools.md")
    Invoke-Checked uv @("run", "--locked", "lma", "skill", "pack",
        "skills/lost-media-investigation", $skill)
    Invoke-Checked uv @("build", "--wheel", "--out-dir", $dist)
    Invoke-Checked uv @("export", "--locked", "--no-dev", "--no-emit-project",
        "--no-hashes", "--output-file", $constraints) | Out-Null
    Invoke-Checked uv @("tool", "install", "--force", "--python", $basePython,
        "--constraints", $constraints, $wheel)

    $bin = (Invoke-Checked uv @("tool", "dir", "--bin")).Trim()
    $lma = Join-Path $bin "lma.exe"
    Invoke-Checked uv @("tool", "update-shell")
    Invoke-Checked $lma @("skill", "install", $skill)

    if ($RegisterMcp) {
        $prior = & codex mcp get lost-media-agent --json 2>$null
        if ($LASTEXITCODE -ne 0) {
            Invoke-Checked codex @("mcp", "add", "lost-media-agent", "--", $lma, "mcp")
        }
        else {
            $configuration = $prior | ConvertFrom-Json
            if ($configuration.transport.command -ne $lma -or
                @($configuration.transport.args).Count -ne 1 -or
                $configuration.transport.args[0] -ne "mcp" -or $configuration.enabled -eq $false) {
                throw "The existing lost-media-agent MCP entry has a different configuration."
            }
        }
    }

    Write-Output "Program $lma"
    Write-Output "Wheel $wheel"
    Write-Output "Skill package $skill"
}
finally {
    Pop-Location
    if (Test-Path -LiteralPath $constraints) {
        Remove-Item -LiteralPath $constraints
    }
}
