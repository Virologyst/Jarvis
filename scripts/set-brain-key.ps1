# Put a secret key in the brain PC's .env and restart the brain, without the key appearing on
# screen, in chat, in a command line or in any log. Run on a PC that can `ssh jarvis-pc`:
#   powershell -ExecutionPolicy Bypass -File scripts\set-brain-key.ps1 ANTHROPIC_API_KEY
#   powershell -ExecutionPolicy Bypass -File scripts\set-brain-key.ps1 JARVIS_BRAVE_API_KEY
# It asks for the key (typing is hidden), sends it over SSH on standard input, replaces that line
# in C:\Users\Jarvis\Jarvis\.env, and restarts the brain so it's used straight away.
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet("ANTHROPIC_API_KEY", "JARVIS_BRAVE_API_KEY", "JARVIS_GITHUB_TOKEN")]
    [string]$Name,
    [string]$BrainHost = "jarvis-pc"
)
$ErrorActionPreference = "Stop"

$secure = Read-Host "Paste the new $Name (it won't show), then press Enter" -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try { $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr).Trim() }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
if (-not $plain) { throw "Nothing was entered, so nothing changed." }
if ($plain -match "\s") { throw "That has spaces or line breaks in it; paste just the key." }
$b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($plain))
$plain = $null

$remote = @"
`$v = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('$b64'))
`$p = 'C:\Users\Jarvis\Jarvis\.env'
`$lines = @(Get-Content `$p | Where-Object { `$_ -notmatch '^$Name=' })
`$lines += '$Name=' + `$v
[IO.File]::WriteAllLines(`$p, `$lines)
Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { `$_.CommandLine -match 'jarvis_brain' -and `$_.CommandLine -notmatch 'supervis' } | ForEach-Object { Stop-Process -Id `$_.ProcessId -Force }
'OK: saved $Name on the brain PC and restarted the brain (back in about 30 seconds).'
"@
$remote | ssh $BrainHost "powershell -NoProfile -Command -" 2>$null
$b64 = $null; $remote = $null
