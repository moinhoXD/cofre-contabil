\xef\xbb\xbf; Inno Setup (gratuito): https://jrsoftware.org/isdl.php
[Setup]
AppName=Cofre Contábil
AppVersion=1.0
AppPublisher=Cofre Contábil
DefaultDirName={autopf}\CofreContabil
DefaultGroupName=Cofre Contábil
OutputDir=installer
OutputBaseFilename=CofreContabil-Setup
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\CofreContabil.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "brazilianportuguese"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[Tasks]
Name: "desktopicon"; Description: "Criar atalho na Área de Trabalho"; GroupDescription: "Atalhos:"

[Files]
Source: "dist\CofreContabil\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "exemplo\*"; DestDir: "{app}\exemplo"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "LEIA-ME.txt"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\Cofre Contábil"; Filename: "{app}\CofreContabil.exe"
Name: "{autodesktop}\Cofre Contábil"; Filename: "{app}\CofreContabil.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\CofreContabil.exe"; Description: "Abrir o Cofre Contábil"; Flags: nowait postinstall skipifsilent
