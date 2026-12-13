Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName WindowsBase
Add-Type -AssemblyName UIAutomationTypes
$ErrorActionPreference = 'Stop'
$points = @(
    @(700, 700), @(1100, 700), @(1600, 700),
    @(700, 1000), @(1100, 1000), @(1600, 1000),
    @(400, 300), @(1600, 300)
)
foreach ($p in $points) {
    $pt = [System.Windows.Point]::new([double]$p[0], [double]$p[1])
    try {
        $el = [Windows.Automation.AutomationElement]::FromPoint($pt)
        if ($null -eq $el) { "POINT($($p[0]),$($p[1])) -> null"; continue }
        $r = $el.Current.BoundingRectangle
        $name = $el.Current.Name
        if ($name.Length -gt 80) { $name = $name.Substring(0,80) + '...' }
        $line = "POINT($($p[0]),$($p[1])) -> [$($el.Current.ControlType.ProgrammaticName)] name='$name' class='$($el.Current.ClassName)' fw='$($el.Current.FrameworkId)' rect=$([int]$r.X),$([int]$r.Y),$([int]$r.Width)x$([int]$r.Height)"
        "LINE: $line"
        # Walk up 4 levels for context
        $cur = $el
        for ($i=0; $i -lt 4 -and $null -ne $cur; $i++) {
            $n = $cur.Current.Name
            if ($n.Length -gt 60) { $n = $n.Substring(0,60) + '...' }
            "  UP$i [$($cur.Current.ControlType.ProgrammaticName)] '$n' class='$($cur.Current.ClassName)'"
            $cur = [Windows.Automation.TreeWalker]::ControlViewWalker.GetParent($cur)
        }
        try {
            $tp = $el.GetCurrentPattern([Windows.Automation.TextPattern]::Pattern)
            if ($null -ne $tp) {
                $txt = $tp.DocumentRange.GetText(-1)
                if ($txt.Length -gt 200) { $txt = $txt.Substring(0,200) + '...' }
                "  TEXTPATTERN: $($txt -replace "`r?`n", ' / ')"
            }
        } catch { "  TEXTPATTERN: none ($($_.Exception.Message))" }
    } catch { "POINT($($p[0]),$($p[1])) -> ERR $($_.Exception.Message)" }
}
