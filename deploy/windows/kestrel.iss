; Kestrel for Windows. Per user, no administrator rights. Build: iscc /DAppVersion=x.y.z deploy\windows\kestrel.iss
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{6B7B9E63-6D0D-4C3B-9C8B-6B1F9E5D2A41}
AppName=Kestrel
AppVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\Kestrel
DefaultGroupName=Kestrel
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\..\dist
OutputBaseFilename=Kestrel-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
UninstallDisplayName=Kestrel
UninstallDisplayIcon={app}\kestrel.exe

[Files]
Source: "..\..\dist\kestrel\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{group}\Kestrel"; Filename: "{app}\kestrel.exe"
Name: "{group}\Kestrel - STOP trading (kill switch)"; Filename: "{app}\kestrel.exe"; Parameters: "freeze --pause"
Name: "{group}\Share my trades (beta testers)"; Filename: "{app}\kestrel.exe"; Parameters: "share-on --pause"
Name: "{group}\Stop sharing my trades"; Filename: "{app}\kestrel.exe"; Parameters: "share off --pause"
Name: "{group}\Tester monitor"; Filename: "{app}\kestrel.exe"; Parameters: "monitor-open"
Name: "{group}\Tester monitor - invite a tester"; Filename: "{app}\kestrel.exe"; Parameters: "invite --pause"
Name: "{autodesktop}\Kestrel"; Filename: "{app}\kestrel.exe"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"

[Run]
Filename: "{app}\kestrel.exe"; Description: "Start Kestrel now"; Flags: postinstall nowait skipifsilent unchecked
