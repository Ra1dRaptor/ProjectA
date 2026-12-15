' ProjectA hidden launcher (v2.2.0)
' 以完全隐藏窗口方式启动 run_bridge.bat（计划任务 ProjectA_Service 的 Action 指向本文件）。
' 自定位：与本脚本同目录的 run_bridge.bat，项目目录可整体迁移。
' 状态查看：check_status.bat（双击运行）或微信内发 projecta status。
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = dir
sh.Run """" & dir & "\run_bridge.bat""", 0, False
