' start_hidden.vbs -- silently launch x_to_qq_monitor.py (no console window)
' Place a shortcut of this file in shell:startup for boot autostart.
' Reads optional pythonw_path.txt next to this script; falls back to PATH lookup.
Option Explicit

Dim fso, shell, baseDir, pythonw, cmd

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = ReadPathFile(baseDir & "\pythonw_path.txt", "pythonw.exe")
If pythonw <> "pythonw.exe" Then
    If Not fso.FileExists(pythonw) Then pythonw = "pythonw.exe"
End If

shell.CurrentDirectory = baseDir
cmd = """" & pythonw & """ """ & baseDir & "\x_to_qq_monitor.py"""
shell.Run cmd, 0, False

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
