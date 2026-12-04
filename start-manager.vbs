Option Explicit
Dim shell, fso, root, python, command
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = root
python = root & "\.venv\Scripts\pythonw.exe"
If Not fso.FileExists(python) Then python = "pythonw.exe"
command = Chr(34) & python & Chr(34) & " " & Chr(34) & root & "\desktop_app.py" & Chr(34)
If WScript.Arguments.Named.Exists("start-service") Then command = command & " --start-service"
shell.Run command, 1, False
