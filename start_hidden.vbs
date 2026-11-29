Option Explicit
' start_hidden.vbs -- start only the monitor, silently (no console window).
' pythonw_path.txt (written by 2_配置向导.bat) tells it which pythonw.exe to use.

Dim fso, shell, baseDir, pythonwExe, monitorPy

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
monitorPy = baseDir & "\x_to_qq_monitor.py"
pythonwExe = "pythonw.exe"

If fso.FileExists(baseDir & "\pythonw_path.txt") Then
    Dim f, s
    On Error Resume Next
    Set f = fso.OpenTextFile(baseDir & "\pythonw_path.txt", 1)
    s = Trim(f.ReadLine)
    f.Close
    If Len(s) > 0 And fso.FileExists(s) Then pythonwExe = s
    Err.Clear
    On Error GoTo 0
End If

If Not fso.FileExists(monitorPy) Then
    MsgBox "x_to_qq_monitor.py not found in:" & vbCrLf & baseDir, 16, "X -> QQ"
    WScript.Quit 1
End If

shell.CurrentDirectory = baseDir
shell.Run """" & pythonwExe & """ """ & monitorPy & """", 0, False
