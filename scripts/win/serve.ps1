# llama-cpp-launchpad for Windows (PowerShell 5.1+ or PowerShell 7).
# Pick a .gguf model and an interface with the arrow keys, then serve it with llama.cpp's llama-server.
#
# Settings (all optional, via environment variables):
#   MODELS_DIR      folder with your .gguf files          (default: <project>\models)
#   LLAMA_SERVER    path to llama-server.exe              (default: auto-detected)
#   PORT            port to serve on                      (default: 8080)
#   KILL_EXISTING   1 = stop running llama-server first   (default: 1, set 0 to disable)
#   OPEN_BROWSER    1 = open the web UI when ready        (default: 1, set 0 to disable)
#   UI              default | translation | tasks: skip the interface menu and use this one
#   EXTRA_ARGS      extra flags passed to llama-server    (e.g. "-t 8 -c 8192")

$ErrorActionPreference = 'Stop'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir   = Split-Path -Parent (Split-Path -Parent $ScriptDir)   # project root (scripts\win -> root)

function Get-Setting([string]$Name, [string]$Default) {
    $v = [Environment]::GetEnvironmentVariable($Name)
    if ([string]::IsNullOrEmpty($v)) { return $Default } else { return $v }
}

$ModelsDir    = Get-Setting 'MODELS_DIR' (Join-Path $RootDir 'models')
$Port         = Get-Setting 'PORT' '8080'
$KillExisting = Get-Setting 'KILL_EXISTING' '1'
$OpenBrowser  = Get-Setting 'OPEN_BROWSER' '1'
$ExtraArgs    = Get-Setting 'EXTRA_ARGS' ''
$UiChoice     = (Get-Setting 'UI' '').ToLower()

# --- Guard rails on EXTRA_ARGS (same rules as utils/chat_server.py unsafe_extra) --------------------------------
# llama-server always listens on this computer only (--host 127.0.0.1 below). EXTRA_ARGS come last and would win,
# so a network --host (unless LP_ALLOW_LAN=1) and flags that make llama-server download a model by itself are refused.
# Any flag that is not in $AllowedFlags is refused too (LP_ALLOW_ANY_ARGS=1 turns that off; the download refusal and
# the --host rule stay). $AllowedFlags is the same list as utils/chat_server.py (tests/test_harness.py compares them).
$AllowedFlags = '
-t --threads -tb --threads-batch -C --cpu-mask -Cr --cpu-range --cpu-strict --prio --poll -Cb --cpu-mask-batch
-Crb --cpu-range-batch --cpu-strict-batch --prio-batch --poll-batch
-c --ctx-size -n --predict --n-predict -b --batch-size -ub --ubatch-size --keep --swa-full -fa --flash-attn
--perf --no-perf -e --escape --no-escape
--rope-scaling --rope-scale --rope-freq-base --rope-freq-scale --yarn-orig-ctx --yarn-ext-factor
--yarn-attn-factor --yarn-beta-slow --yarn-beta-fast
-kvo --kv-offload -nkvo --no-kv-offload --repack -nr --no-repack --no-host -ctk --cache-type-k -ctv --cache-type-v
-lm --load-mode -lzm --lazy-mode --mmap --no-mmap --mlock --numa -dev --device
-ot --override-tensor -cmoe --cpu-moe -ncmoe --n-cpu-moe --moe-cache-mib --moe-cache-cpu-share -ncffn --n-cpu-ffn
-ngl --gpu-layers --n-gpu-layers -sm --split-mode -ts --tensor-split -mg --main-gpu
-fit --fit -fitt --fit-target -fitc --fit-ctx --check-tensors --override-kv --op-offload --no-op-offload
--lora --lora-scaled --lora-init-without-apply
--control-vector --control-vector-scaled --control-vector-layer-range
--log-disable --log-colors --log-jsonl --no-log-jsonl -v --verbose --log-verbose -lv --verbosity --log-verbosity
--log-prefix --no-log-prefix --log-timestamps --no-log-timestamps --offline
--spec-draft-type-k -ctkd --cache-type-k-draft --spec-draft-type-v -ctvd --cache-type-v-draft
--samplers -s --seed --sampler-seq --sampling-seq --ignore-eos --temp --temperature --top-k --top-p --min-p
--top-nsigma --top-n-sigma --xtc-probability --xtc-threshold --typical --typical-p --repeat-last-n
--repeat-penalty --presence-penalty --frequency-penalty --dry-multiplier --dry-base --dry-allowed-length
--dry-penalty-last-n --dry-sequence-breaker --adaptive-target --adaptive-decay --dynatemp-range --dynatemp-exp
--mirostat --mirostat-lr --mirostat-ent -l --logit-bias --grammar --grammar-file -j --json-schema -jf
--json-schema-file -bs --backend-sampling --defrag-thold
--spec-draft-threads -td --threads-draft --spec-draft-threads-batch -tbd --threads-batch-draft
--spec-draft-cpu-mask -Cd --cpu-mask-draft --spec-draft-cpu-range -Crd --cpu-range-draft
--spec-draft-cpu-strict --cpu-strict-draft --spec-draft-prio --prio-draft --spec-draft-poll --poll-draft
--spec-draft-cpu-mask-batch -Cbd --cpu-mask-batch-draft --spec-draft-cpu-strict-batch --cpu-strict-batch-draft
--spec-draft-prio-batch --prio-batch-draft --spec-draft-poll-batch --poll-batch-draft
--spec-draft-override-tensor -otd --override-tensor-draft --spec-draft-cpu-moe -cmoed --cpu-moe-draft
--spec-draft-n-cpu-moe --spec-draft-ncmoe -ncmoed --n-cpu-moe-draft --spec-draft-n-max --spec-draft-n-min
--spec-draft-n-ubatch --spec-synth-len --spec-synth-rates --spec-draft-p-split --draft-p-split --spec-draft-p-min
--draft-p-min --spec-draft-backend-sampling --no-spec-draft-backend-sampling --spec-draft-sampling
--spec-draft-device -devd --device-draft --spec-draft-ngl -ngld --gpu-layers-draft --n-gpu-layers-draft
--spec-draft-model -md --model-draft --spec-type
--spec-ngram-mod-n-min --spec-ngram-mod-n-max --spec-ngram-mod-n-match
--spec-ngram-simple-size-n --spec-ngram-simple-size-m --spec-ngram-simple-min-hits
--spec-ngram-map-k-size-n --spec-ngram-map-k-size-m --spec-ngram-map-k-min-hits
--spec-ngram-map-k4v-size-n --spec-ngram-map-k4v-size-m --spec-ngram-map-k4v-min-hits
--kv-unified-per-slot -ctxcp --ctx-checkpoints --swa-checkpoints -cms --checkpoint-min-step -cram --cache-ram
-kvu --kv-unified -no-kvu --no-kv-unified --cache-idle-slots --no-cache-idle-slots
--context-shift --no-context-shift -r --reverse-prompt -sp --special --warmup --no-warmup --spm-infill --pooling
-np --parallel -cb --cont-batching -nocb --no-cont-batching
-mm --mmproj --mmproj-auto --no-mmproj --no-mmproj-auto --mmproj-offload --no-mmproj-offload -mmdev
--mmproj-device --image-min-tokens --image-max-tokens --mtmd-batch-max-tokens --video-fps
--video-timestamp-interval -a --alias --tags --embd-normalize --host
--ui --webui --no-ui --no-webui --embedding --embeddings --rerank --reranking --chat-template-kwargs
-to --timeout --sse-ping-interval --threads-http --cache-prompt --no-cache-prompt --cache-reuse --metrics
--slots --no-slots -sps --slot-prompt-similarity --sleep-idle-seconds --tts-lang --tts-voice
--jinja --no-jinja --reasoning-format -rea --reasoning --reasoning-effort --reasoning-budget
--reasoning-budget-message --reasoning-preserve --no-reasoning-preserve --chat-template --chat-template-file
--skip-chat-parsing --no-skip-chat-parsing --prefill-assistant --no-prefill-assistant
'
$AllowedList = @($AllowedFlags -split '\s+' | Where-Object { $_ })
$extraList = @($ExtraArgs -split '\s+' | Where-Object { $_ })
for ($i = 0; $i -lt $extraList.Count; $i++) {
    $a = $extraList[$i]
    $flag = ($a -split '=', 2)[0]
    if ($flag.StartsWith('--')) { $flag = $flag.Replace('_', '-') }   # llama.cpp reads _ as - in long option names
    if ($flag -cmatch '^(-hf[a-z]*|--hf-[a-z-]+|-mu|--model-url|-mmu|--mmproj-url|-dr|--docker-repo|--(embd-gemma|fim-qwen-[0-9.]+b|gpt-oss-[0-9]+b|vision-gemma-[0-9]+b)-(default|spec))$') {
        Write-Host "EXTRA_ARGS contains $flag, which makes llama-server download a model by itself (no SHA-256 check). Download models with the setup page instead." -ForegroundColor Red
        exit 2
    }
    if ($flag -ceq '--host' -and (Get-Setting 'LP_ALLOW_LAN' '') -ne '1') {
        if ($a -ne $flag) { $value = ($a -split '=', 2)[1] }
        elseif ($i + 1 -lt $extraList.Count) { $value = $extraList[$i + 1] }
        else { $value = '' }
        if (@('127.0.0.1', 'localhost', '::1') -notcontains $value) {
            if (-not $value) { $value = '(nothing given)' }
            Write-Host "EXTRA_ARGS asks llama-server to listen on $value, which lets other computers on your network use the model, with no password. Remove --host from EXTRA_ARGS, or set LP_ALLOW_LAN=1 if you really want that." -ForegroundColor Red
            exit 2
        }
    }
    if ((Get-Setting 'LP_ALLOW_ANY_ARGS' '') -ne '1' -and $flag.StartsWith('-') -and $flag -cnotmatch '^-[0-9.]' -and $AllowedList -cnotcontains $flag) {
        Write-Host "EXTRA_ARGS contains $flag, which is not on the list of llama-server flags this launcher passes on (speed, memory, sampling, context, chat template and similar settings). Flags that fetch files, open a proxy or tools, or change what llama-server serves or listens on are left out. Remove it, or set LP_ALLOW_ANY_ARGS=1 to pass any flag (downloads and a network --host stay refused)." -ForegroundColor Red
        exit 2
    }
}

# --- Locate llama-server -----------------------------------------------------
function Find-LlamaServer {
    $override = Get-Setting 'LLAMA_SERVER' ''
    if ($override) { return $override }
    $cmd = Get-Command llama-server -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $local = Join-Path $RootDir 'bin\llama-server.exe'
    if (Test-Path $local) { return $local }
    return $null
}

$Server = Find-LlamaServer
if (-not $Server -or -not (Test-Path $Server)) {
    Write-Host 'Could not find llama-server.' -ForegroundColor Red
    Write-Host "Looked in: `$env:LLAMA_SERVER, your PATH, $RootDir\bin"
    Write-Host ''
    Write-Host 'Install llama.cpp, for example:  winget install llama.cpp'
    Write-Host 'Then open a NEW terminal so it is on your PATH (see README.md), or run:'
    Write-Host '  $env:LLAMA_SERVER = "C:\path\to\llama-server.exe"'
    exit 1
}

# --- Stop any running server -------------------------------------------------
if ($KillExisting -eq '1') {
    $running = Get-Process -Name 'llama-server' -ErrorAction SilentlyContinue
    if ($running) {
        Write-Host '* Stopping running llama-server... ' -ForegroundColor Yellow -NoNewline
        $running | Stop-Process -Force -ErrorAction SilentlyContinue
        for ($i = 0; $i -lt 50; $i++) {
            if (-not (Get-Process -Name 'llama-server' -ErrorAction SilentlyContinue)) { break }
            Start-Sleep -Milliseconds 100
        }
        Write-Host 'done'
    }
}

# --- model-setup is optional: it needs Python 3 (standard library only) ------
$SetupScript = Join-Path $RootDir 'utils\model_setup.py'
$Py = $null
foreach ($name in 'py', 'python') {
    $c = Get-Command $name -ErrorAction SilentlyContinue
    if ($c -and $c.Source -notlike '*WindowsApps*') { $Py = $c.Source; break }   # skip the Microsoft Store stub
}
function Invoke-ModelSetup([string[]]$Arguments) {
    # Only the py launcher takes -3 (python.exe also matches 'py*', and Python 3 rejects -3)
    if ((Split-Path -Leaf $Py) -in @('py.exe', 'py')) { & $Py -3 $SetupScript @Arguments } else { & $Py $SetupScript @Arguments }
}

# Weekly nudge: offer to check for new models that fit this machine (silent unless it is due)
if ($Py -and [Environment]::UserInteractive -and -not [Console]::IsInputRedirected) { Invoke-ModelSetup @('--weekly-prompt') }

# --- Collect models (skip multimodal projector files) ------------------------
# A split model (name-00001-of-00003.gguf ...) is one model: list its first part once, sized as the whole set,
# and leave out the other parts and any set that is missing a part (llama-server must start from part 1).
$allGguf = @(Get-ChildItem -Path $ModelsDir -Filter '*.gguf' -File -ErrorAction SilentlyContinue |
             Where-Object { $_.Name -notlike '*mmproj*' } | Sort-Object Name)   # projectors, also repo-prefixed ones
$models = @()
foreach ($f in $allGguf) {
    if ($f.Name -match '^(?<stem>.+)-(?<n>\d{5})-of-(?<total>\d{5})\.gguf$') {
        if ([int]$Matches.n -ne 1) { continue }
        $stem = $Matches.stem; $total = [int]$Matches.total; $parts = @()
        for ($i = 1; $i -le $total; $i++) {
            $want = '{0}-{1:D5}-of-{2:D5}.gguf' -f $stem, $i, $total
            $parts += @($allGguf | Where-Object { $_.Name -eq $want })
        }
        if ($parts.Count -ne $total) { continue }
        $size = [long]0; foreach ($p in $parts) { $size += $p.Length }
        $models += [pscustomobject]@{ Name = $f.Name; FullName = $f.FullName; Length = $size }
    } else {
        $models += [pscustomobject]@{ Name = $f.Name; FullName = $f.FullName; Length = $f.Length }
    }
}
if ($models.Count -eq 0) {
    Write-Host "No .gguf models found in $ModelsDir" -ForegroundColor Red
    if ($Py) {
        Write-Host 'Not sure which model suits your machine? model-setup picks one for you:'
        Write-Host '  scripts\win\model-setup.bat'
        if (-not [Console]::IsInputRedirected) {
            $ans = Read-Host 'Run it now? [Y/n]'
            if ($ans -notmatch '^(n|no)$') { Invoke-ModelSetup @(); exit 0 }
        }
    } else {
        Write-Host 'Download one, e.g. from https://huggingface.co/ggml-org (see README.md).'
    }
    exit 1
}

function Format-Size([long]$Bytes) {
    if ($Bytes -ge 1GB) { return ('{0:N1}G' -f ($Bytes / 1GB)) }
    return ('{0:N0}M' -f ($Bytes / 1MB))
}

# --- Arrow-key menu ----------------------------------------------------------
$script:menuSel = 0
$script:menuTop = 0
$script:menuItems = @()
$script:menuNotes = @()

function Show-Menu {
    [Console]::SetCursorPosition(0, $script:menuTop)
    $width = [Math]::Max(20, [Console]::WindowWidth - 1)
    for ($i = 0; $i -lt $script:menuItems.Count; $i++) {
        if ($i -eq $script:menuSel) {
            $line = ('  > {0,-42} {1,13}' -f $script:menuItems[$i], $script:menuNotes[$i]).PadRight($width)
            Write-Host $line -ForegroundColor Yellow
        } else {
            $line = ('    {0,-42} {1,13}' -f $script:menuItems[$i], $script:menuNotes[$i]).PadRight($width)
            Write-Host $line -ForegroundColor DarkGray
        }
    }
}

# Shows a menu, returns the chosen index. The menu collapses once you choose.
function Select-Menu([string]$Title, [string[]]$Items, [string[]]$Notes) {
    $script:menuItems = $Items; $script:menuNotes = $Notes; $script:menuSel = 0
    Write-Host '  ' -NoNewline
    Write-Host $Title -NoNewline
    Write-Host '  Up/Down move, Enter select, Q quit' -ForegroundColor DarkGray
    Write-Host ''
    # Print once so the console scrolls if needed, then remember where the menu starts.
    for ($i = 0; $i -lt $Items.Count; $i++) { Write-Host '' }
    $script:menuTop = [Console]::CursorTop - $Items.Count
    try {
        [Console]::CursorVisible = $false
        Show-Menu
        while ($true) {
            $key = [Console]::ReadKey($true)
            switch ($key.Key) {
                'UpArrow'   { if ($script:menuSel -gt 0) { $script:menuSel-- } }
                'DownArrow' { if ($script:menuSel -lt $Items.Count - 1) { $script:menuSel++ } }
                'Escape'    { exit 0 }
                'Q'         { exit 0 }
                'K'         { if ($script:menuSel -gt 0) { $script:menuSel-- } }
                'J'         { if ($script:menuSel -lt $Items.Count - 1) { $script:menuSel++ } }
            }
            if ($key.Key -eq 'Enter') { break }
            Show-Menu
        }
    } finally {
        [Console]::CursorVisible = $true
    }
    # Collapse the menu (items + blank line + heading) so the next step starts clean
    $heading = $script:menuTop - 2
    [Console]::SetCursorPosition(0, $heading)
    $blank = ' ' * ([Math]::Max(20, [Console]::WindowWidth - 1))
    for ($i = 0; $i -lt $Items.Count + 2; $i++) { Write-Host $blank }
    [Console]::SetCursorPosition(0, $heading)
    return $script:menuSel
}

function Write-Choice([string]$Label, [string]$Value) {
    Write-Host '  * ' -ForegroundColor Green -NoNewline
    Write-Host ('{0,-10}' -f $Label) -ForegroundColor DarkGray -NoNewline
    Write-Host $Value
}

$interactive = -not [Console]::IsInputRedirected

# --- Step 1: model -----------------------------------------------------------
if ($interactive) {
    Write-Host ''
    Write-Host '  * llama-cpp-launchpad  ' -ForegroundColor Yellow -NoNewline
    Write-Host 'local model server' -ForegroundColor DarkGray
    Write-Host "  $ModelsDir" -ForegroundColor DarkGray
    Write-Host ''
    $notes = @($models | ForEach-Object { Format-Size $_.Length })
    $modelIdx = Select-Menu 'Choose a model' @($models | ForEach-Object { $_.Name }) $notes
} else {
    # Non-interactive: read a 1-based number from stdin
    $modelIdx = [int](Read-Host) - 1
    if ($modelIdx -lt 0 -or $modelIdx -ge $models.Count) { Write-Host 'Invalid model choice'; exit 1 }
}
$model = $models[$modelIdx]
if ($interactive) { Write-Choice 'Model' $model.Name }

# --- Step 2: interface -------------------------------------------------------
$uiNames = @('llama.cpp Default', 'Translation', 'Tasks')
$uiKeys  = @('default', 'translation', 'tasks')
$uiIdx = [Array]::IndexOf($uiKeys, $UiChoice)
if ($uiIdx -lt 0) {
    if ($interactive) {
        Write-Host ''
        $uiIdx = Select-Menu 'Choose an interface' $uiNames @('built-in chat', 'translator', 'summarize, explain code, rewrite')
    } else {
        $u = $null
        try { $u = Read-Host } catch { }
        if ([string]::IsNullOrWhiteSpace($u)) { $u = '1' }
        $uiIdx = [int]$u - 1
        if ($uiIdx -lt 0 -or $uiIdx -ge $uiKeys.Count) { Write-Host 'Invalid interface choice'; exit 1 }
    }
}
Write-Choice 'Interface' $uiNames[$uiIdx]
$UiMode = $uiKeys[$uiIdx]

# --- Serve -------------------------------------------------------------------
$Url = "http://localhost:$Port"
Write-Host ''
Write-Host '  * ' -ForegroundColor Green -NoNewline
Write-Host "Loading $($model.Name)"
Write-Host '  Serving at ' -ForegroundColor DarkGray -NoNewline
Write-Host $Url -ForegroundColor Cyan -NoNewline
Write-Host '  (Ctrl+C to stop)' -ForegroundColor DarkGray
Write-Host ''

# Open the browser once the server is up
if ($OpenBrowser -eq '1') {
    Start-Job -ScriptBlock {
        param($Url)
        for ($i = 0; $i -lt 120; $i++) {
            try {
                Invoke-WebRequest -Uri "$Url/health" -UseBasicParsing -TimeoutSec 2 | Out-Null
                Start-Process $Url
                return
            } catch { Start-Sleep -Seconds 1 }
        }
    } -ArgumentList $Url | Out-Null
}

$serverArgs = @('-m', $model.FullName, '--host', '127.0.0.1', '--port', $Port)
if ($UiMode -ne 'default') {      # translation, tasks: a page of this project, served with --path
    $uiDir = Join-Path (Join-Path $RootDir 'ui') $UiMode
    if (Test-Path (Join-Path $uiDir 'index.html')) {
        $serverArgs += @('--path', $uiDir)
    } else {
        Write-Host "$($uiNames[$uiIdx]) UI not found at $uiDir, using the default." -ForegroundColor Red
    }
}
# Image support: the projector downloaded from the same repo as the model (both carry a .source record), passed
# only when this llama-server lists --mmproj in its --help (an old build would refuse to start).
$sourceFile = "$($model.FullName).source"
if (Test-Path -LiteralPath $sourceFile) {
    $repo = (Get-Content -LiteralPath $sourceFile -Raw).Trim()
    $proj = Get-ChildItem -Path $ModelsDir -Filter '*.gguf' -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -like '*mmproj*' } | Sort-Object Name |
        Where-Object { (Test-Path -LiteralPath "$($_.FullName).source") -and
                       ((Get-Content -LiteralPath "$($_.FullName).source" -Raw).Trim() -eq $repo) } |
        Select-Object -First 1
    if ($proj) {
        # Windows PowerShell 5.1 turns a program's stderr lines (llama.cpp's backend log) into errors, and 'Stop'
        # would end the script: read --help with errors allowed.
        $savedPref = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
        try { $helpText = (& $Server --help 2>&1 | Out-String) } catch { $helpText = '' }
        finally { $ErrorActionPreference = $savedPref }
        if ($helpText -match '(^|[\s,])--mmproj([\s,]|$)') {
            $serverArgs += @('--mmproj', $proj.FullName)
            Write-Host "  Image support $($proj.Name)" -ForegroundColor DarkGray
        } else {
            Write-Host '  Image support file found, but this llama-server has no --mmproj: not loaded' -ForegroundColor DarkGray
        }
    }
}
# Settings saved for this model on the setup page (model_setup.py --profile-args: one argument per line, already
# checked against this llama-server's --help). They go before EXTRA_ARGS, so flags set there still win.
if ($Py) {
    $savedPref = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    $savedServer = $env:LLAMA_SERVER; $env:LLAMA_SERVER = $Server       # check against the server run below
    try { $profileArgs = @(Invoke-ModelSetup @('--profile-args', $model.Name) 2>$null | ForEach-Object { "$_".Trim() } | Where-Object { $_ }) }
    catch { $profileArgs = @() }
    finally { $ErrorActionPreference = $savedPref; $env:LLAMA_SERVER = $savedServer }
    if ($profileArgs.Count -gt 0) {
        Write-Host "  Settings saved on the setup page: $($profileArgs -join ' ')" -ForegroundColor DarkGray
        $serverArgs += $profileArgs
    }
}
if ($extraList.Count) { $serverArgs += $extraList }   # exactly the flags checked above
& $Server @serverArgs
