[Setup]
AppId=Podle.Illuminate
AppName=PodleIlluminate
AppVersion=0.1.0
AppPublisher=Podle
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.22000
DefaultDirName={localappdata}\Programs\PodleIlluminate
DisableDirPage=yes
DisableProgramGroupPage=yes
UninstallDisplayIcon={app}\PodleIlluminate.exe
SetupIconFile=illuminate.ico
WizardStyle=modern
Compression=lzma/fast
SolidCompression=yes
OutputBaseFilename=podle-illuminate-setup
CloseApplications=no
RestartApplications=no

[Files]
Source: "{#Stage}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs
; New users only. Never overwrite, merge into or remove a checkout or an existing data folder.
Source: "..\devices.toml"; DestDir: "{code:DataHome}"; Flags: onlyifdoesntexist uninsneveruninstall; Check: SeedData
Source: "..\apps.toml"; DestDir: "{code:DataHome}"; Flags: onlyifdoesntexist uninsneveruninstall; Check: SeedData
Source: "..\profiles\*.toml"; DestDir: "{code:DataHome}\profiles"; Flags: onlyifdoesntexist uninsneveruninstall; Check: SeedData

[Registry]
Root: HKCU; Subkey: "Software\PodleIlluminate"; ValueType: string; ValueName: "DataHome"; ValueData: "{code:DataHome}"

[Icons]
Name: "{userprograms}\PodleIlluminate"; Filename: "{app}\PodleIlluminate.exe"; AppUserModelID: "Podle.Illuminate"

[Code]
var
  Home: String;
  Seed: Boolean;

function DataHome(Param: String): String;
begin
  Result := Home;
end;

function SeedData(): Boolean;
begin
  Result := Seed;
end;

function InitializeSetup(): Boolean;
begin
  Result := True;
  if not RegQueryStringValue(HKCU, 'Software\PodleIlluminate', 'DataHome', Home) then begin
    Home := ExpandConstant('{userdocs}\projects\PodleIlluminate');
    if not DirExists(Home) then Home := ExpandConstant('{%USERPROFILE}\Documents\projects\PodleIlluminate');
    if not DirExists(Home) then begin
      Home := ExpandConstant('{localappdata}\PodleIlluminate\data');
      Seed := not DirExists(Home);
    end;
  end;
end;

function AppClosed(): Boolean;
begin
  Result := not CheckForMutexes('Local\PodleIlluminate.Desktop');
  if not Result then MsgBox('Choose Quit in the PodleIlluminate tray menu and wait for L-Connect to return first.', mbError, MB_OK);
end;

function InitializeUninstall(): Boolean;
begin
  Result := AppClosed();
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  if not AppClosed() then Result := 'PodleIlluminate is still running.';
end;
