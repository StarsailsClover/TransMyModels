' Hidden launcher for the TransMyModels relay watchdog.
' Usage: wscript run-hidden.vbs <full-path-to-watchdog.ps1>
Dim sh, ps1, cmd
Set sh = CreateObject("WScript.Shell")
ps1 = WScript.Arguments(0)
cmd = "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File """ & ps1 & """"
sh.Run cmd, 0, False
