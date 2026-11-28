using System;
using System.Diagnostics;
using System.IO;
class Launcher {
  static int Main(string[] args) {
    string script=Path.Combine(AppDomain.CurrentDomain.BaseDirectory,"Start-QQStack.ps1");
    string shell=@"C:\Users\LocalUser\.cache\codex-runtimes\codex-primary-runtime\dependencies\native\powershell\pwsh.exe";
    if(!File.Exists(script)||!File.Exists(shell)) { Console.WriteLine("Launcher files missing."); return 1; }
    string switches="";
    foreach(string arg in args) {
      if(arg=="--check-only") switches+=" -CheckOnly";
      else if(arg=="--no-pause") switches+=" -NoPause";
      else {Console.WriteLine("Unknown option");return 1;}
    }
    var p=Process.Start(new ProcessStartInfo(shell,"-NoProfile -ExecutionPolicy Bypass -File \""+script+"\""+switches){UseShellExecute=false});
    p.WaitForExit();return p.ExitCode;
  }
}
