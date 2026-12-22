<#
Synthesize the benchmark clips with the voices built into Windows, which report
the exact time each word starts. Writes <id>-<voice>.wav and .words.json.
Needs Windows PowerShell 5.1: powershell -ExecutionPolicy Bypass -File bench/make_clips.ps1 -Out clips
#>
param(
    [Parameter(Mandatory)][string]$Out,
    [string]$Scripts
)
$ErrorActionPreference = 'Stop'
if (-not $Scripts) { $Scripts = Join-Path $PSScriptRoot 'scripts.json' }
New-Item -ItemType Directory -Force $Out | Out-Null
$Out = (Resolve-Path $Out).Path

Add-Type -AssemblyName System.Runtime.WindowsRuntime
[void][Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media.SpeechSynthesis, ContentType = WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
$asTask = $asTask.MakeGenericMethod([Windows.Media.SpeechSynthesis.SpeechSynthesisStream])

$voices = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices | Where-Object Language -like 'en-*'
if (-not $voices) { throw 'No English Windows voice installed.' }
$texts = Get-Content $Scripts -Raw -Encoding UTF8 | ConvertFrom-Json
$inv = [Globalization.CultureInfo]::InvariantCulture

foreach ($voice in $voices) {
    $synth = New-Object Windows.Media.SpeechSynthesis.SpeechSynthesizer
    $synth.Voice = $voice
    $synth.Options.IncludeWordBoundaryMetadata = $true
    foreach ($s in $texts) {
        $body = [regex]::Replace($s.text, '\{(\d+)\}', '<break time="$1ms"/>')
        $synth.Options.SpeakingRate = [double]$s.rate
        $ssml = "<speak version=`"1.0`" xmlns=`"http://www.w3.org/2001/10/synthesis`" xml:lang=`"$($voice.Language)`">$body</speak>"
        $task = $asTask.Invoke($null, @($synth.SynthesizeSsmlToStreamAsync($ssml)))
        $task.Wait()
        $name = '{0}-{1}' -f $s.id, ($voice.DisplayName -replace '^Microsoft ', '').ToLower()
        $file = [IO.File]::Create((Join-Path $Out "$name.wav"))
        [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($task.Result).CopyTo($file)
        $file.Close()
        $words = foreach ($track in $task.Result.TimedMetadataTracks) {
            foreach ($cue in $track.Cues) {
                '  {{"text": "{0}", "start": {1}}}' -f $cue.Text, $cue.StartTime.TotalSeconds.ToString('0.000', $inv)
            }
        }
        $json = "[`n" + ($words -join ",`n") + "`n]`n"
        [IO.File]::WriteAllText((Join-Path $Out "$name.words.json"), $json)
    }
}
"$(@($voices).Count * @($texts).Count) clips in $Out"
