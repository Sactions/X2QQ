Option Explicit
' start_boot.vbs -- logon launcher for the X -> QQ push stack.
'
' Reads optional path files next to this script:
'   pythonw_path.txt    full path to pythonw.exe (falls back to PATH lookup)
'   snowluma_path.txt   protocol-side folder; empty/missing = do not start it
'   protocol_url.txt    OneBot11 HTTP url to wait for (default 127.0.0.1:3000)
'
' Flow: start the protocol side (if configured) -> poll its HTTP port until it
' answers (default: up to 300s) -> start the monitor. A 401/403 counts as ready,
' because that only means "server is up but wants a token".
'
' Safe to run twice: parts already running are skipped.
' Log: boot.log next to this script.
'
' Usage:
'   start_boot.vbs                      real launch
'   start_boot.vbs --dry-run [seconds]  report only, no process, no waiting

Dim fso, shell, baseDir, pythonwExe, monitorPy, snowDir, nodeExe, protocolUrl
Dim maxWaitSec, dryRun, didStart, ready, waited, argIndex

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

baseDir     = fso.GetParentFolderName(WScript.ScriptFullName)
monitorPy   = baseDir & "\x_to_qq_monitor.py"
pythonwExe  = ReadPathFile(baseDir & "\pythonw_path.txt", "pythonw.exe")
snowDir     = ReadPathFile(baseDir & "\snowluma_path.txt", "")
protocolUrl = ReadPathFile(baseDir & "\protocol_url.txt", "http://127.0.0.1:3000/")
maxWaitSec  = 300
dryRun      = False
didStart    = False
ready       = False
waited      = 0

If Len(snowDir) > 0 Then nodeExe = fso.BuildPath(snowDir, "node.exe")

' Recorded pythonw may be gone after a Python reinstall -> fall back to PATH.
If pythonwExe <> "pythonw.exe" Then
    If Not fso.FileExists(pythonwExe) Then pythonwExe = "pythonw.exe"
End If

For argIndex = 0 To WScript.Arguments.Count - 1
    If LCase(WScript.Arguments(argIndex)) = "--dry-run" Then
        dryRun = True
    ElseIf IsNumeric(WScript.Arguments(argIndex)) Then
        maxWaitSec = CLng(WScript.Arguments(argIndex))
    End If
Next

LogMsg "---- start_boot begin (dryRun=" & CStr(dryRun) & ", maxWait=" & CStr(maxWaitSec) & "s) ----"

' ---------- 1) protocol side ----------
If Len(nodeExe) = 0 Then
    LogMsg "protocol side not configured, skip (start it manually)"
ElseIf Not fso.FileExists(nodeExe) Then
    LogMsg "WARN protocol side not found: " & nodeExe
ElseIf IsProcessRunning("index.mjs", "node.exe") Then
    LogMsg "protocol side already running, skip"
Else
    LogMsg "launching protocol side: " & nodeExe
    If Not dryRun Then
        shell.CurrentDirectory = snowDir
        shell.Run """" & nodeExe & """ """ & snowDir & "\index.mjs""", 0, False
        didStart = True
    End If
End If

' ---------- 2) wait until its HTTP port answers ----------
If Not dryRun Then
    Do While waited < maxWaitSec
        If IsHttpUp(protocolUrl) Then
            ready = True
            LogMsg "protocol side ready after " & CStr(waited) & "s (" & protocolUrl & ")"
            Exit Do
        End If
        WScript.Sleep 5000
        waited = waited + 5
        If waited Mod 30 = 0 Then
            LogMsg "still waiting for protocol side (" & CStr(waited) & "s / " & CStr(maxWaitSec) & "s)"
        End If
    Loop
    If Not ready Then
        If didStart Then
            LogMsg "WARN protocol side NOT ready after " & CStr(maxWaitSec) & "s - QQ may not be logged in; open the protocol-side WebUI and scan the QR code"
        Else
            LogMsg "protocol side not running (not configured to start) - monitor starts anyway and retries every cycle"
        End If
    End If
Else
    LogMsg "dry-run: would wait up to " & CStr(maxWaitSec) & "s for " & protocolUrl
End If

' ---------- 3) monitor ----------
If Not fso.FileExists(monitorPy) Then
    LogMsg "ERROR x_to_qq_monitor.py not found in " & baseDir
    If Not dryRun Then MsgBox "x_to_qq_monitor.py not found in:" & vbCrLf & baseDir, 16, "X -> QQ"
ElseIf IsProcessRunning("x_to_qq_monitor.py", "pythonw.exe") Then
    LogMsg "monitor already running, skip"
Else
    LogMsg "launching monitor: " & pythonwExe
    If Not dryRun Then
        shell.CurrentDirectory = baseDir
        shell.Run """" & pythonwExe & """ """ & monitorPy & """", 0, False
    End If
End If

LogMsg "---- start_boot end ----"

' ---------- helpers ----------
Sub LogMsg(msg)
    Dim f
    On Error Resume Next
    Set f = fso.OpenTextFile(baseDir & "\boot.log", 8, True)
    If Err.Number = 0 Then
        f.WriteLine FormatDateTime(Now, 0) & "  " & msg
        f.Close
    End If
    Err.Clear
    On Error GoTo 0
End Sub

' Any HTTP answer (200/401/403/...) means the server is listening.
Function IsHttpUp(url)
    Dim http
    IsHttpUp = False
    On Error Resume Next
    Set http = CreateObject("MSXML2.ServerXMLHTTP.6.0")
    If Err.Number <> 0 Then
        Err.Clear
        On Error GoTo 0
        Exit Function
    End If
    http.setTimeouts 2000, 2000, 2000, 2000
    http.setProxy 1          ' 1 = direct, ignore system proxy
    http.open "GET", url, False
    http.send
    If Err.Number = 0 Then IsHttpUp = True
    Err.Clear
    On Error GoTo 0
End Function

Function ReadPathFile(file, fallback)
    Dim s
    ReadPathFile = fallback
    If Not fso.FileExists(file) Then Exit Function
    s = Trim(ReadTextUtf8(file) & "")
    If Len(s) > 0 Then
        If AscW(Left(s, 1)) = -257 Or AscW(Left(s, 1)) = 65279 Then s = Trim(Mid(s, 2))
    End If
    If Len(s) > 0 Then ReadPathFile = s
End Function

' ADODB.Stream decodes UTF-8 (and swallows the BOM) correctly, unlike FSO+ANSI.
Function ReadTextUtf8(file)
    Dim st, text
    ReadTextUtf8 = ""
    On Error Resume Next
    Set st = CreateObject("ADODB.Stream")
    If Err.Number = 0 Then
        st.Type = 2
        st.Charset = "utf-8"
        st.Open
        st.LoadFromFile file
        text = st.ReadText(-2)
        st.Close
        If Err.Number = 0 Then ReadTextUtf8 = text
    End If
    Err.Clear
    On Error GoTo 0
    If Len(ReadTextUtf8) = 0 Then ReadTextUtf8 = ReadTextAnsi(file)
End Function

Function ReadTextAnsi(file)
    Dim f, s
    ReadTextAnsi = ""
    On Error Resume Next
    Set f = fso.OpenTextFile(file, 1)
    s = Trim(f.ReadLine & "")
    f.Close
    Err.Clear
    On Error GoTo 0
    ReadTextAnsi = s
End Function

' marker must appear in the command line; exeName must match the image name
Function IsProcessRunning(marker, exeName)
    Dim wmi, procs, p, nm, cl
    IsProcessRunning = False
    On Error Resume Next
    Set wmi = GetObject("winmgmts:\\.\root\cimv2")
    If Err.Number <> 0 Then
        Err.Clear
        On Error GoTo 0
        Exit Function
    End If
    Set procs = wmi.ExecQuery("SELECT Name, CommandLine FROM Win32_Process")
    If Err.Number = 0 Then
        If Not procs Is Nothing Then
            For Each p In procs
                nm = ""
                If Not IsNull(p.Name) Then nm = LCase(p.Name)
                cl = ""
                If Not IsNull(p.CommandLine) Then cl = LCase(p.CommandLine)
                If nm = LCase(exeName) Then
                    If InStr(cl, LCase(marker)) > 0 Then
                        IsProcessRunning = True
                        Exit For
                    End If
                End If
            Next
        End If
    End If
    Err.Clear
    On Error GoTo 0
End Function
