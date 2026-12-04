Option Explicit
' start_snowluma_hidden.vbs -- start SnowLuma silently (no console window).
' Reads the SnowLuma directory from snowluma_path.txt next to this script.

Dim fso, shell, baseDir, snowDir, nodeExe, entry, cmd

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
snowDir = ReadPathFile(baseDir & "\snowluma_path.txt", "")

If Len(snowDir) = 0 Then
    MsgBox "snowluma_path.txt is missing or empty." & vbCrLf & "Run 2_config_wizard or write the SnowLuma folder path to snowluma_path.txt.", 48, "SnowLuma"
    WScript.Quit 1
End If

nodeExe = fso.BuildPath(snowDir, "node.exe")
entry = fso.BuildPath(snowDir, "index.mjs")

If Not fso.FileExists(nodeExe) Or Not fso.FileExists(entry) Then
    MsgBox "SnowLuma not found in:" & vbCrLf & snowDir & vbCrLf & vbCrLf & "Check snowluma_path.txt.", 16, "SnowLuma"
    WScript.Quit 1
End If

shell.CurrentDirectory = snowDir
cmd = """" & nodeExe & """ """ & entry & """"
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
