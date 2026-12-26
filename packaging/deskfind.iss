; SPDX-License-Identifier: AGPL-3.0-or-later
; Copyright (C) 2026 Navadeep Pantulwar
;
; Inno Setup script for deskfind-setup.exe. Built by packaging/build.py, which passes
; /DAppVersion, /DSourceDir (the PyInstaller folder), /DOutputDir and /DIconFile.
;
; Installs for the current user only: no administrator rights, nothing outside the user's
; profile. The search index (%LOCALAPPDATA%\deskfind) is kept on uninstall unless the user
; says otherwise, because a copy of deskfind run from source shares it.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{DE2F4F03-1FC2-45A3-9E40-FB06AABA6B0C}
AppName=deskfind
AppVersion={#AppVersion}
AppVerName=deskfind {#AppVersion}
AppPublisher=Navadeep Pantulwar
AppPublisherURL=https://github.com/pantulwarnavadeep/desktop-search-engine
AppSupportURL=https://github.com/pantulwarnavadeep/desktop-search-engine/issues
AppComments=Find your files by asking: local, private desktop search
PrivilegesRequired=lowest
DefaultDirName={autopf}\deskfind
DisableProgramGroupPage=yes
DisableReadyPage=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
OutputDir={#OutputDir}
OutputBaseFilename=deskfind-setup-{#AppVersion}
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\deskfind-app.exe
UninstallDisplayName=deskfind
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
ChangesEnvironment=yes
CloseApplications=no
VersionInfoVersion={#AppVersion}
VersionInfoDescription=deskfind setup

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; Flags: unchecked
Name: "addtopath"; Description: "Let me type &deskfind in PowerShell or Command Prompt (adds it to PATH)"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[InstallDelete]
; an update replaces the whole bundle, so no stale library from an older version is left behind
Type: filesandordirs; Name: "{app}\_internal"

[Icons]
Name: "{autoprograms}\deskfind"; Filename: "{app}\deskfind-app.exe"; Comment: "Search your files (Alt+Space)"
; the desktop shortcut is made in [Code]: Windows Security's Controlled folder access may block
; writing to the Desktop, and that must not stop the install (it did in 0.1.0)

[UninstallDelete]
Type: files; Name: "{autodesktop}\deskfind.lnk"

[Run]
Filename: "{app}\deskfind-app.exe"; Description: "Start deskfind now"; Flags: nowait postinstall skipifsilent

[Code]
const
  RunKey = 'Software\Microsoft\Windows\CurrentVersion\Run';
  RunValue = 'deskfind watcher';
  EnvKey = 'Environment';

{ Ask a running deskfind to close (it stops its watcher cleanly), then make sure it is gone. }
procedure CloseRunningApp;
var
  Code: Integer;
begin
  if FileExists(ExpandConstant('{app}\deskfind.exe')) then
  begin
    if Exec(ExpandConstant('{app}\deskfind.exe'), 'tray --quit', '', SW_HIDE, ewWaitUntilTerminated, Code) and (Code = 0) then
      Sleep(4000);
  end;
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM deskfind-app.exe', '', SW_HIDE, ewWaitUntilTerminated, Code);
end;

procedure PathAdd(Dir: string);
var
  Paths: string;
begin
  if not RegQueryStringValue(HKCU, EnvKey, 'Path', Paths) then
    Paths := '';
  if Pos(';' + Uppercase(Dir) + ';', ';' + Uppercase(Paths) + ';') > 0 then
    exit;
  if (Paths <> '') and (Copy(Paths, Length(Paths), 1) <> ';') then
    Paths := Paths + ';';
  RegWriteExpandStringValue(HKCU, EnvKey, 'Path', Paths + Dir);
end;

procedure PathRemove(Dir: string);
var
  Paths: string;
  P: Integer;
begin
  if not RegQueryStringValue(HKCU, EnvKey, 'Path', Paths) then
    exit;
  P := Pos(';' + Uppercase(Dir) + ';', ';' + Uppercase(Paths) + ';');
  if P = 0 then
    exit;
  if P > 1 then
    Delete(Paths, P - 1, Length(Dir) + 1)
  else
    Delete(Paths, 1, Length(Dir) + 1);
  RegWriteExpandStringValue(HKCU, EnvKey, 'Path', Paths);
end;

{ Only remove the start-at-login entry if it starts this installed copy. }
procedure RemoveAutostart;
var
  Cmd: string;
begin
  if RegQueryStringValue(HKCU, RunKey, RunValue, Cmd) then
    if Pos(Uppercase(ExpandConstant('{app}')), Uppercase(Cmd)) > 0 then
      RegDeleteValue(HKCU, RunKey, RunValue);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  CloseRunningApp;
  Result := '';
end;

{ A blocked or failed desktop shortcut is not worth failing the install over. }
procedure DesktopShortcut;
begin
  try
    CreateShellLink(ExpandConstant('{autodesktop}\deskfind.lnk'), 'Search your files (Alt+Space)',
                    ExpandConstant('{app}\deskfind-app.exe'), '', ExpandConstant('{app}'), '', 0, SW_SHOWNORMAL);
  except
    Log('desktop shortcut not created: ' + GetExceptionMessage);
    if not WizardSilent then
      MsgBox('deskfind is installed, but Windows did not let Setup put a shortcut on your Desktop.' + #13#10#13#10 +
             'This usually means Windows Security''s "Controlled folder access" is on. Nothing else is affected: ' +
             'open deskfind from the Start menu, or drag it from there onto your Desktop.', mbInformation, MB_OK);
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    if WizardIsTaskSelected('addtopath') then
      PathAdd(ExpandConstant('{app}'));
    if WizardIsTaskSelected('desktopicon') then
      DesktopShortcut;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Data: string;
begin
  if CurUninstallStep = usUninstall then
  begin
    CloseRunningApp;
    RemoveAutostart;
    PathRemove(ExpandConstant('{app}'));
  end;
  if CurUninstallStep = usPostUninstall then
  begin
    Data := ExpandConstant('{localappdata}\deskfind');
    if DirExists(Data) and not UninstallSilent then
      if MsgBox('Also delete the search index and settings?' + #13#10 + Data + #13#10#13#10 +
                'Your own files are never touched. Keep it if you plan to install deskfind again.',
                mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(Data, True, True, True);
  end;
end;
