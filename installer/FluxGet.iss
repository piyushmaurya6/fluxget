; FluxGet Windows Installer Script (Inno Setup 6)
#define MyAppName "FluxGet"
#define MyAppVersion "1.1.0"
#define MyAppPublisher "FluxGet Contributors"
#define MyAppURL "https://github.com/piyushmaurya6/fluxget"
#define MyAppExeName "FluxGet.exe"

[Setup]
AppId={{8F3B9C1A-4D2E-4A91-9C7B-2E5A8B41D101}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=FluxGet-Setup-{#MyAppVersion}
SetupIconFile=..\assets\fluxget.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "autostart"; Description: "Launch FluxGet minimized in system tray when Windows starts"; GroupDescription: "Startup:"; Flags: checkedonce

[Files]
Source: "..\dist\FluxGet\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Google\Chrome\NativeMessagingHosts\com.fluxget.native"; ValueType: string; ValueName: ""; ValueData: "{app}\com.fluxget.native.json"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Microsoft\Edge\NativeMessagingHosts\com.fluxget.native"; ValueType: string; ValueName: ""; ValueData: "{app}\com.fluxget.native.json"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "FluxGet"; ValueData: """{app}\{#MyAppExeName}"" --minimized"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[Code]
procedure CurStepChanged(CurStep: TSetupStep);
var
  JsonPath: String;
  HostPath: String;
  JsonContent: String;
begin
  if CurStep = ssPostInstall then
  begin
    JsonPath := ExpandConstant('{app}\com.fluxget.native.json');
    HostPath := ExpandConstant('{app}\FluxGetNativeHost.exe');
    StringChangeEx(HostPath, '\', '\\', True);
    JsonContent := '{' + #13#10 +
      '  "name": "com.fluxget.native",' + #13#10 +
      '  "description": "FluxGet Native Messaging Host",' + #13#10 +
      '  "path": "' + HostPath + '",' + #13#10 +
      '  "type": "stdio",' + #13#10 +
      '  "allowed_origins": [' + #13#10 +
      '    "chrome-extension://replace-with-your-extension-id/"' + #13#10 +
      '  ]' + #13#10 +
      '}' + #13#10;
    SaveStringToFile(JsonPath, JsonContent, False);
  end;
end;
