' ===================================================================
'  Photo Cleaner  起動(黒い画面を出さない)
'  同じフォルダの PhotoCleaner.exe を起こします。写真・フォルダを落とすこともできます。
'  --- keep this file in CP932 (Shift-JIS) with CRLF line endings ---
' ===================================================================
Option Explicit
Const APP_NAME = "Photo Cleaner"
Dim shell, fso, here, exe, line, a
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
exe = fso.BuildPath(here, "PhotoCleaner.exe")
If Not fso.FileExists(exe) Then
    MsgBox "PhotoCleaner.exe が見つかりません。" & vbCrLf & "Start.vbs と同じフォルダに置いてください。" & vbCrLf & here, vbCritical, APP_NAME
    WScript.Quit 1
End If
line = """" & exe & """"
For Each a In WScript.Arguments
    line = line & " """ & a & """"
Next
shell.CurrentDirectory = here
shell.Run line, 1, False
