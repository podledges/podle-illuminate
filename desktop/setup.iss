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

[InstallDelete]
Type: filesandordirs; Name: "{app}\src"
Type: filesandordirs; Name: "{app}\runtime"
Type: filesandordirs; Name: "{app}\scripts"

[UninstallDelete]
Type: filesandordirs; Name: "{app}\src"
Type: filesandordirs; Name: "{app}\runtime"
Type: filesandordirs; Name: "{app}\scripts"

[Registry]
Root: HKCU; Subkey: "Software\PodleIlluminate"; ValueType: string; ValueName: "DataHome"; ValueData: "{code:DataHome}"

[Icons]
Name: "{userprograms}\PodleIlluminate"; Filename: "{app}\PodleIlluminate.exe"; AppUserModelID: "Podle.Illuminate"

[Code]
var
  Home: String;

function DataHome(Param: String): String;
begin
  Result := Home;
end;

function InitializeSetup(): Boolean;
begin
  if not RegQueryStringValue(HKCU, 'Software\PodleIlluminate', 'DataHome', Home) then begin
    Home := ExpandConstant('{userdocs}\projects\PodleIlluminate');
    if not DirExists(Home) then Home := ExpandConstant('{%USERPROFILE}\Documents\projects\PodleIlluminate');
  end;
  Result := DirExists(Home);
  if not Result then
    SuppressibleMsgBox('Setup could not find your PodleIlluminate folder at ' + Home + '. Put it there and run setup again. Nothing changed.',
      mbCriticalError, MB_OK, IDOK);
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
