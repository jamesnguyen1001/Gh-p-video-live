Option Explicit
Dim fso, shell, appDir, pythonw, ytDlpDir, appPy, runBat, localBin, userDenoBin, curPath
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

Function HasExecutable(exeName, extraDirs, shellObj, fsoObj)
    Dim candidate, pathParts, rawPath, dirItem, expandedDir, envScope, scopePath, extraDir
    HasExecutable = False

    For Each extraDir In extraDirs
        If Len(extraDir) > 0 And fsoObj.FolderExists(extraDir) Then
            candidate = fsoObj.BuildPath(extraDir, exeName)
            If fsoObj.FileExists(candidate) Then
                HasExecutable = True
                Exit Function
            End If
        End If
    Next

    rawPath = ""
    For Each envScope In Array("Process", "User", "System")
        On Error Resume Next
        scopePath = shellObj.Environment(envScope)("PATH")
        On Error GoTo 0
        If Len(scopePath) > 0 Then
            If Len(rawPath) > 0 Then
                rawPath = rawPath & ";" & scopePath
            Else
                rawPath = scopePath
            End If
        End If
    Next

    pathParts = Split(rawPath, ";")
    For Each dirItem In pathParts
        dirItem = Trim(Replace(dirItem, """", ""))
        If Len(dirItem) > 0 Then
            expandedDir = shellObj.ExpandEnvironmentStrings(dirItem)
            If fsoObj.FolderExists(expandedDir) Then
                candidate = fsoObj.BuildPath(expandedDir, exeName)
                If fsoObj.FileExists(candidate) Then
                    HasExecutable = True
                    Exit Function
                End If
            End If
        End If
    Next
End Function

appDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = fso.BuildPath(appDir, ".venv\Scripts\pythonw.exe")
ytDlpDir = fso.BuildPath(appDir, ".venv\Lib\site-packages\yt_dlp")
appPy = fso.BuildPath(appDir, "app.py")
runBat = fso.BuildPath(appDir, "run.bat")
localBin = fso.BuildPath(appDir, "bin")
userDenoBin = shell.ExpandEnvironmentStrings("%USERPROFILE%\.deno\bin")

curPath = shell.Environment("Process")("PATH")
If fso.FolderExists(userDenoBin) Then
    curPath = userDenoBin & ";" & curPath
End If
If fso.FolderExists(localBin) Then
    curPath = localBin & ";" & curPath
End If
shell.Environment("Process")("PATH") = curPath

shell.CurrentDirectory = appDir

If fso.FileExists(pythonw) And fso.FolderExists(ytDlpDir) And fso.FileExists(appPy) _
   And HasExecutable("ffmpeg.exe", Array(localBin), shell, fso) _
   And HasExecutable("ffprobe.exe", Array(localBin), shell, fso) _
   And HasExecutable("deno.exe", Array(localBin, userDenoBin), shell, fso) Then
    shell.Run """" & pythonw & """ """ & appPy & """", 0, False
Else
    shell.Run """" & runBat & """", 1, False
End If
