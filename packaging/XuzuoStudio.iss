; Application identity and version come from workbench/version.py via build.ps1.
; Runtime data is created by the application outside {app}, not by this installer.
#ifndef AppVersion
  #error AppVersion must be supplied by build.ps1
#endif
#ifndef SourceDir
  #error SourceDir must point at the audited onedir bundle
#endif
#ifndef OutputDir
  #error OutputDir must be supplied by build.ps1
#endif
#ifdef NativeCandidate
  #ifdef NativeRelease
    #error Select one native package edition
  #endif
#endif
#ifndef NativeCandidate
  #ifndef NativeRelease
    #error Select NativeCandidate or NativeRelease
  #endif
#endif
#ifdef NativeCandidate
  #define ShortcutName "序作 原生候选"
  #define StopShortcutName "退出序作原生候选"
#else
  #define ShortcutName "序作"
  #define StopShortcutName "退出序作工作台"
#endif

[Setup]
#ifdef NativeCandidate
AppId=XuzuoStudioNativeCandidate
AppName=序作 原生候选
DefaultDirName={localappdata}\Programs\XuzuoStudioNativeCandidate
DefaultGroupName=序作 原生候选
AppMutex=Local\XuzuoStudioNativeCandidate
UninstallDisplayName=序作 原生候选
#else
AppId=XuzuoStudio
AppName=序作
DefaultDirName={localappdata}\Programs\XuzuoStudio
DefaultGroupName=序作
AppMutex=Local\XuzuoStudio
UninstallDisplayName=序作
#endif
AppVersion={#AppVersion}
AppPublisher=序作项目
PrivilegesRequired=lowest
DisableProgramGroupPage=yes
UsePreviousAppDir=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
CloseApplications=no
RestartApplications=no
UninstallDisplayIcon={app}\XuzuoStudio.exe
OutputDir={#OutputDir}
#ifdef NativeCandidate
OutputBaseFilename=XuzuoStudio-Setup-{#AppVersion}-NativeCandidate-x64
#else
OutputBaseFilename=XuzuoStudio-Setup-{#AppVersion}-NativeRelease-x64
#endif
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
DisableWelcomePage=no
ShowLanguageDialog=no
SetupIconFile=assets\xuzuo.ico
WizardImageFile=assets\wizard-large.png
WizardSmallImageFile=assets\wizard-small.png
WizardImageStretch=yes
SetupLogging=yes
SignedUninstaller=no
InfoAfterFile=install-notes.txt

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#OwnedInventory}"; DestDir: "{app}"; DestName: "xuzuo-install-files-v1.txt"; Flags: ignoreversion
Source: "{#BootstrapInventory}"; DestName: "xuzuo-previous-files.txt"; Flags: dontcopy

[Icons]
Name: "{group}\{#ShortcutName}"; Filename: "{app}\XuzuoStudio.exe"; Parameters: "{code:WorkspaceParameters}"; WorkingDir: "{app}"
Name: "{group}\{#StopShortcutName}"; Filename: "{app}\XuzuoStudio.exe"; Parameters: "{code:WorkspaceParameters|stop}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#ShortcutName}"; Filename: "{app}\XuzuoStudio.exe"; Parameters: "{code:WorkspaceParameters}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\XuzuoStudio.exe"; Parameters: "{code:WorkspaceParameters}"; Description: "打开序作工作台"; Flags: nowait postinstall skipifsilent

; No UninstallDelete entries: uninstall does not remove business data or profiles.

[Code]
#include "installer_cleanup.iss"
#ifdef NativeCandidate
function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if FileExists(ExpandConstant('{app}\XuzuoStudio.exe')) and
     not FileExists(ExpandConstant('{app}\_internal\workbench\native-candidate.marker')) then
    Result := '该文件夹已有正式版序作。请选择单独的原生候选安装目录。';
end;
#elif Defined(NativeRelease)
function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if FileExists(ExpandConstant('{app}\_internal\workbench\native-candidate.marker')) then
    Result := '该文件夹已有原生候选版。请选择正式版安装目录。';
end;
#endif

function IsAbsoluteDataDirectory(Value: String): Boolean;
var
  Tail: String;
  Separator: Integer;
begin
  Result := False;
  if Length(Value) >= 3 then
    Result := (((Value[1] >= 'A') and (Value[1] <= 'Z')) or
      ((Value[1] >= 'a') and (Value[1] <= 'z'))) and (Copy(Value, 2, 2) = ':\');
  if Copy(Value, 1, 2) = '\\' then
  begin
    Tail := Copy(Value, 3, Length(Value));
    Separator := Pos('\', Tail);
    Result := (Separator > 1) and (Length(Tail) > Separator);
  end;
end;

function WorkspaceParameters(Param: String): String;
var
  DataDirectory: String;
  QuotedDirectory: String;
  Index: Integer;
begin
  Result := '';
#ifdef NativeCandidate
  if RegQueryStringValue(HKCU, 'Software\XuzuoStudioNativeCandidate', 'DataDirectory', DataDirectory) then
#else
  if RegQueryStringValue(HKCU, 'Software\XuzuoStudio', 'DataDirectory', DataDirectory) then
#endif
  begin
    if (Pos('"', DataDirectory) = 0) and IsAbsoluteDataDirectory(DataDirectory) then
    begin
      QuotedDirectory := DataDirectory;
      Index := Length(DataDirectory);
      { Windows command lines require trailing backslashes to be doubled before a closing quote. }
      while Index > 0 do
      begin
        if DataDirectory[Index] <> '\' then
          Break;
        QuotedDirectory := QuotedDirectory + '\';
        Index := Index - 1;
      end;
      Result := '--saved-workspace --data-dir "' + QuotedDirectory + '"';
    end;
  end;
  if Param = 'stop' then
  begin
    if Result <> '' then
      Result := Result + ' ';
    Result := Result + '--headless --stop';
  end;
#ifdef NativeCandidate
  if Param <> 'stop' then
  begin
    if Result <> '' then
      Result := Result + ' ';
    Result := Result + '--native-desktop "' + ExpandConstant('{app}\native\Xuzuo.Desktop.exe') + '" --no-workers';
  end;
#endif
end;