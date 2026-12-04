; 海克斯大乱斗助手安装包。由 packaging/package.ps1 调用（build.ps1 打完程序目录后也走它）。
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
; 程序目录和输出目录可以从外面指定：正式包是在别处打好、签过名的目录（见 packaging/package.ps1）
#ifndef Dist
  #define Dist "..\build\dist\AramHex"
#endif
#ifndef OutDir
  #define OutDir "..\build\installer"
#endif
; 程序目录里最长的相对路径（含 _internal\），由 package.ps1 算好传进来；没传时只按装好的旧版实际算
#ifndef MaxRelPath
  #define MaxRelPath 0
#endif

[Setup]
AppId={{1107079E-6C48-46FD-938D-04B1C3EA9A72}
AppName=AramHex 海克斯大乱斗助手
AppVersion={#AppVersion}
AppPublisher=czgreat
AppPublisherURL=https://github.com/czgreat/aramhex
AppSupportURL=https://github.com/czgreat/aramhex/issues
AppUpdatesURL=https://github.com/czgreat/aramhex/releases
DefaultDirName={localappdata}\Programs\AramHex
DefaultGroupName=海克斯大乱斗助手
; 装到用户目录，不需要管理员权限；始终"只为当前用户安装"（卸载信息写在 HKCU），在线更新才能改「应用」列表里的版本号
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=force
; 同时只能运行一个安装程序：两个安装器交替备份、恢复会把对方装好的文件删掉。
; 1.3.1：再加一个 Global\ 名字，另一个会话（远程桌面、切换用户）里开着的安装器也挡得住
SetupMutex=AramHexSetup,Global\AramHexSetup
OutputDir={#OutDir}
OutputBaseFilename=AramHex-Setup-{#AppVersion}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName=海克斯大乱斗助手
UninstallDisplayIcon={app}\AramHex.exe
SetupIconFile=lolhex.ico
#ifdef Terms
LicenseFile={#Terms}
#else
LicenseFile=..\LICENSE
#endif

[Languages]
Name: "chs"; MessagesFile: "ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："

[Files]
Source: "{#Dist}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\NOTICE.md"; DestDir: "{app}"; Flags: ignoreversion
#ifdef Terms
Source: "{#Terms}"; DestDir: "{app}"; DestName: "使用条款.txt"; Flags: ignoreversion
#endif

[InstallDelete]
; 升级时先清掉旧的程序文件（onedir 目录合并安装，否则旧版本多出来的文件会留下）
Type: filesandordirs; Name: "{app}\_internal"

[UninstallDelete]
; 增量更新会往 _internal 里加安装时没有的文件，卸载记录里没有它们，这里整目录删掉
Type: filesandordirs; Name: "{app}\_internal"
; _setup_old 和它的作废记号不放这里：卸载时由 RetireSetupOld 按顺序处理，记号只在目录删干净后才删
; 安装失败回滚时挪开的新 _internal（见 RestoreOldProgram），回滚没做完会留下
Type: filesandordirs; Name: "{app}\_setup_new"
; 增量更新的暂存、备份目录和结果记号。锁文件 .aramhex-install.lock 卸载时还占着，在 DeinitializeUninstall 里删
Type: filesandordirs; Name: "{app}\_update_stage"
Type: filesandordirs; Name: "{app}\_update_old"
Type: filesandordirs; Name: "{app}\_update_new"
Type: files; Name: "{app}\update-failed.txt"
Type: files; Name: "{app}\update-rollback-incomplete.txt"

[Icons]
Name: "{group}\海克斯大乱斗助手"; Filename: "{app}\AramHex.exe"
Name: "{group}\卸载海克斯大乱斗助手"; Filename: "{uninstallexe}"
Name: "{userdesktop}\海克斯大乱斗助手"; Filename: "{app}\AramHex.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\AramHex.exe"; Description: "立即启动"; Flags: nowait postinstall skipifsilent

[UninstallRun]
; 覆盖旧版卸载日志里带相同 RunOnceId 的条目。实际清理在下面按安装路径执行。
Filename: "{cmd}"; Parameters: "/d /c exit /b 0"; Flags: runhidden; RunOnceId: "KillAramHex"

[Code]
const
  RunKey = 'Software\Microsoft\Windows\CurrentVersion\Run';
  UninstallKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{1107079E-6C48-46FD-938D-04B1C3EA9A72}_is1';
  { 增量更新脚本运行期间占着这两个互斥体（lolhex/patch.py 的 APPLY_MUTEX、APPLY_MUTEX_GLOBAL）。
    1.3.1：Global\ 的名字另一个会话里也看得到；CheckForMutexes 任一个在就算 }
  ApplyMutex = 'AramHexApplyUpdate,Global\AramHexApplyUpdate';
  { 和 patch.py 的 TRANSACTION_LOCK 一致：程序目录里的这个文件，谁独占打开谁持有。
    以前是全机共用的 Global\ 互斥体，别的本机用户能抢先占住它；改成目录里的文件后只有能写这个目录的人能占，
    不同目录互不等待，进程被强行结束时系统自动释放 }
  TransactionLockName = '.aramhex-install.lock';
  { 装完但旧备份不能作废、已回滚：和 Inno 自带的 7（准备阶段就拒绝、什么都没改）区分开 }
  CommitFailedExitCode = 20;
  { Windows 的路径上限（MAX_PATH 260 含结尾的 0）；_setup_old\ 让备份里的路径比安装目录里长 11 个字符 }
  MaxPathLen = 259;
  BackupExtra = 11;
  DirectoryAttr = $10;
  ReparsePointAttr = $400;

var
  OldBackedUp, InstallFinished, RestoreFailed, SetupCommitFailed: Boolean;
  PreviousDisplayVersion: String;
  HadPreviousDisplayVersion: Boolean;
  TransactionLock: TFileStream;
  WaitPage: TOutputProgressWizardPage;

function TransactionLockPath: String;
begin
  Result := ExpandConstant('{app}\' + TransactionLockName);
end;

function TryAcquireTransaction: Boolean;
begin
  Result := TransactionLock <> nil;
  if Result then Exit;
  try
    if not FileExists(TransactionLockPath) then
      SaveStringToFile(TransactionLockPath, '', False);
    TransactionLock := TFileStream.Create(TransactionLockPath, fmOpenReadWrite or fmShareExclusive);
    Result := True;
  except
    TransactionLock := nil;
    Result := False;
  end;
end;

procedure ReleaseTransactionLock;
begin
  if TransactionLock <> nil then
  begin
    TransactionLock.Free;
    TransactionLock := nil;
  end;
end;

{ 等的时候在向导里显示进度条（SetProgress 会处理窗口消息），窗口不会"未响应"。卸载程序没有向导，ShowWait 传 False }
procedure ShowWaiting(ShowWait: Boolean; Step: Integer);
begin
  if not ShowWait or (WaitPage = nil) then Exit;
  if Step = 0 then WaitPage.Show;
  WaitPage.SetProgress(Step, 360);
end;

procedure HideWaiting(ShowWait: Boolean);
begin
  if ShowWait and (WaitPage <> nil) then WaitPage.Hide;
end;

{ 拿事务锁，被占着时最多等约 3 分钟；再等还不会拿这把锁的旧更新器（ApplyMutex）结束，最多约 3 分钟。
  返回空串表示拿到了；否则是给用户看的原因，锁已放开 }
function AcquireTransaction(ShowWait: Boolean): String;
var
  I: Integer;
begin
  Result := '';
  if not TryAcquireTransaction then
  begin
    I := 0;
    try
      while (not TryAcquireTransaction) and (I < 360) do
      begin
        ShowWaiting(ShowWait, I);
        Sleep(500);
        I := I + 1;
      end;
    finally
      HideWaiting(ShowWait);
    end;
    if TransactionLock = nil then
    begin
      Result := '另一个安装或自动更新正在运行，等了 3 分钟还没结束。请稍后再试。原来装好的程序没有改动。';
      Exit;
    end;
  end;
  I := 0;
  try
    while CheckForMutexes(ApplyMutex) and (I < 360) do
    begin
      ShowWaiting(ShowWait, I);
      Sleep(500);
      I := I + 1;
    end;
  finally
    HideWaiting(ShowWait);
  end;
  if CheckForMutexes(ApplyMutex) then
  begin
    ReleaseTransactionLock;
    Result := '助手正在自动更新，还没有结束。请等几分钟再重新运行安装程序。原来装好的程序没有改动。';
  end;
end;

function SetFileAttributes(lpFileName: String; dwFileAttributes: Cardinal): Boolean;
  external 'SetFileAttributesW@kernel32.dll stdcall';

{ 1.3.1：带只读属性的记号文件 DeleteFile 删不掉，会让每次安装都停在"请重启电脑"，重启也没用。先去掉属性再删 }
procedure DeleteMarker(const Path: String);
begin
  if FileExists(Path) then
  begin
    SetFileAttributes(Path, FILE_ATTRIBUTE_NORMAL);
    DeleteFile(Path);
  end;
end;

procedure CloseInstalledAramHex(const ExePath: String);
var
  Locator, Service, Processes, Process, ProcessPath: Variant;
  I: Integer;
begin
  try
    Locator := CreateOleObject('WbemScripting.SWbemLocator');
    Service := Locator.ConnectServer('.', 'root\CIMV2');
    Processes := Service.ExecQuery('SELECT * FROM Win32_Process WHERE Name = ''AramHex.exe''');
    for I := 0 to Processes.Count - 1 do
    begin
      Process := Processes.ItemIndex(I);
      ProcessPath := Process.ExecutablePath;
      if not VarIsNull(ProcessPath) then
      begin
        if CompareText(ProcessPath, ExePath) = 0 then
        begin
          if Process.Terminate(0) <> 0 then
            Log('Could not close AramHex at the installed path.');
        end;
      end;
    end;
  except
    Log('Could not check running AramHex processes.');
  end;
end;

function AramHexExeFree(const ExePath: String): Boolean;
var
  S: TFileStream;
begin
  Result := True;
  if not FileExists(ExePath) then
    Exit;
  try
    S := TFileStream.Create(ExePath, fmOpenReadWrite or fmShareExclusive);
    S.Free;
  except
    Result := False;
  end;
end;

function WaitAramHexExeFree(const ExePath: String; Tries: Integer): Boolean;
var
  I: Integer;
begin
  Result := AramHexExeFree(ExePath);
  I := 0;
  while (not Result) and (I < Tries) do
  begin
    Sleep(500);
    Result := AramHexExeFree(ExePath);
    I := I + 1;
  end;
end;

function SetupOldDir: String;
begin
  Result := ExpandConstant('{app}\_setup_old');
end;

function RenameWithRetry(const OldName, NewName: String; Tries: Integer): Boolean;
var
  I: Integer;
begin
  Result := RenameFile(OldName, NewName);
  I := 0;
  while (not Result) and (I < Tries) do
  begin
    Sleep(500);
    Result := RenameFile(OldName, NewName);
    I := I + 1;
  end;
end;

{ 覆盖安装前把旧的 _internal 整个挪进 _setup_old、AramHex.exe 复制一份（同一磁盘上改名，不占额外空间）。
  这样 InstallDelete 找不到旧 _internal 可删；装到一半失败（磁盘满、文件被占用、被取消），
  DeinitializeSetup 把它们挪回来，原来的版本还能用。装完才删 _setup_old。
  _setup_old\backup.ok 在 _internal 和 exe 都备份好之后才写：有它说明里面是完整的旧版，
  任何一步恢复不成功都不能删它。 }
function SetupOldMarker: String;
begin
  Result := SetupOldDir + '\backup.ok';
end;

{ 装完要清掉 _setup_old 时先在它外面写这个记号，再删目录。删不干净（有文件被占着）时，
  留下的 _setup_old 可能还带着 backup.ok，但里面已经缺东西了；有这个记号就只清理，不再拿它恢复。
  外面有两个候选名：一个名字被占住（例如同名目录）时用另一个。 }
function SetupOldRetired: String;
begin
  Result := ExpandConstant('{app}\_setup_old.retired');
end;

function SetupOldRetired2: String;
begin
  Result := ExpandConstant('{app}\_setup_old.retired2');
end;

{ 外面的记号都写不进、backup.ok 也删不掉时，目录原样留着（还是完整的旧版），只在里面写这个记号，
  说明它已经不是"上次没装完"留下的，下次安装不能拿它覆盖现在装好的程序。 }
function SetupOldRetiredInner: String;
begin
  Result := SetupOldDir + '\retired';
end;

function SetupOldRetiredOutside: Boolean;
begin
  Result := FileExists(SetupOldRetired) or FileExists(SetupOldRetired2);
end;

function SetupOldIsRetired: Boolean;
begin
  Result := SetupOldRetiredOutside or FileExists(SetupOldRetiredInner);
end;

function SetupOldComplete: Boolean;
begin
  Result := DirExists(SetupOldDir + '\_internal') and FileExists(SetupOldMarker) and not SetupOldIsRetired;
end;

{ 只记录作废，不删备份内容。不能记录时，安装不能对外报告成功。 }
function InvalidateSetupOld: Boolean;
begin
  Result := True;
  if not DirExists(SetupOldDir) or not FileExists(SetupOldMarker) or SetupOldIsRetired then Exit;
  if SaveStringToFile(SetupOldRetired, 'retired', False) and FileExists(SetupOldRetired) then
  begin
    Log('Retired _setup_old with the outside marker.');
    Exit;
  end;
  if SaveStringToFile(SetupOldRetired2, 'retired', False) and FileExists(SetupOldRetired2) then
  begin
    Log('Retired _setup_old with the second outside marker.');
    Exit;
  end;
  DeleteMarker(SetupOldMarker);
  if not FileExists(SetupOldMarker) then
  begin
    Log('Retired _setup_old by removing backup.ok.');
    Exit;
  end;
  Result := SaveStringToFile(SetupOldRetiredInner, 'retired', False) and FileExists(SetupOldRetiredInner);
  if Result then Log('Retired _setup_old with the inner marker.');
end;

{ 作废并删除 _setup_old。顺序保证：目录只有在"外面有作废记号"或"backup.ok 已删掉"时才会被删一部分，
  外面的记号只在目录确实不在了之后才删。所以任何一步失败，留下的残缺目录都不会被当成完整备份。
  返回 True 表示 _setup_old 已经不在了。 }
function RetireSetupOld: Boolean;
var
  Outside: Boolean;
begin
  if not DirExists(SetupOldDir) then
  begin
    DeleteMarker(SetupOldRetired);
    DeleteMarker(SetupOldRetired2);
    { 目录已经没了，记号删不掉也不影响：没有目录就不会拿来恢复 }
    if SetupOldRetiredOutside then
      Log('_setup_old is gone but a retired marker could not be removed.');
    Result := True;
    Exit;
  end;
  Outside := SetupOldRetiredOutside;
  if not Outside then
    Outside := SaveStringToFile(SetupOldRetired, 'retired', False) and FileExists(SetupOldRetired);
  if not Outside then
    Outside := SaveStringToFile(SetupOldRetired2, 'retired', False) and FileExists(SetupOldRetired2);
  { 再删 backup.ok 多挡一层 }
  DeleteMarker(SetupOldMarker);
  if Outside or not FileExists(SetupOldMarker) then
  begin
    DelTree(SetupOldDir, True, True, True);
    if DirExists(SetupOldDir) then
      Log('Could not remove all of _setup_old; it is marked retired and the next setup will remove it.')
    else
    begin
      DeleteMarker(SetupOldRetired);
      DeleteMarker(SetupOldRetired2);
    end;
  end
  else
  begin
    { 一个记号都写不进、backup.ok 也删不掉：不删目录里任何东西，它仍是完整的旧版 }
    if SaveStringToFile(SetupOldRetiredInner, 'retired', False) then
      Log('Could not retire _setup_old from outside; marked it retired inside and kept it whole.')
    else
      Log('Could not retire _setup_old at all; keeping the complete previous program there.');
  end;
  Result := not DirExists(SetupOldDir);
end;

function BackupOldProgram: String;
var
  App, Old: String;
begin
  Result := '';
  App := ExpandConstant('{app}');
  Old := SetupOldDir;
  { 上次装好了、但旧备份没删干净：它不能再当备份用。清不掉就停下，现在装好的程序不动 }
  if SetupOldIsRetired then
  begin
    { 目录删掉了、外面的作废记号却删不掉时也要停：记号还在，这次做的备份不会被认作完整，装失败就没法恢复 }
    if (not RetireSetupOld) or SetupOldRetiredOutside then
    begin
      Result := '上次安装留下的旧文件还被占用，删不掉。请重启电脑后再运行安装程序。现在装好的程序没有改动。';
      Exit;
    end;
    Log('Removed the _setup_old left by the last finished setup.');
  end;
  { 安装目录里既没有 exe 也没有 _internal，_setup_old 里也没有 backup.ok：不是完整备份，也不是"备份做到一半"
    （那时 exe 还在安装目录里），只能是卸载或手动删时没删干净的残留，可能缺文件。不能补成半截备份去恢复：先清掉，清不掉就停。
    带 backup.ok 的不动：卸载会先作废再删（RetireSetupOld），没作废的完整备份可能是上次安装被强停时唯一的旧版 }
  if DirExists(Old) and not FileExists(SetupOldMarker) and not FileExists(App + '\AramHex.exe')
    and not DirExists(App + '\_internal') then
  begin
    if (not RetireSetupOld) or SetupOldRetiredOutside then
    begin
      Result := '上次卸载留下的旧文件还被占用，删不掉。请重启电脑后再运行安装程序。';
      Exit;
    end;
    Log('Removed a _setup_old left behind with no installed program.');
  end;
  { 装完会删 _setup_old，正常失败会挪回去；完整备份还在，说明上次安装被强行结束（断电、杀进程），
    安装目录里可能只装了一半。好的旧版就在 _setup_old：原样留着当这次的备份，不再挪动它 }
  if SetupOldComplete then
  begin
    DelTree(App + '\_internal', True, True, True);
    if DirExists(App + '\_internal') then
    begin
      Result := '上次安装没有装完，有文件还被占用。请重启电脑后再运行安装程序。原来的程序完整保存在安装目录的 _setup_old 文件夹里，不会丢。';
      Exit;
    end;
    OldBackedUp := True;
    Log('Keeping the previous program left by an interrupted setup in _setup_old.');
    Exit;
  end;
  { 备份做到一半被打断：_internal 已经挪进去了，exe 还没备份完，安装还没开始，安装目录里的 exe 仍是旧的 }
  if DirExists(Old + '\_internal') and not DirExists(App + '\_internal') then
  begin
    if FileExists(App + '\AramHex.exe') then
      if not FileCopy(App + '\AramHex.exe', Old + '\AramHex.exe', False) then
      begin
        Result := '安装目录写不进去。原来的程序保存在安装目录的 _setup_old 文件夹里，请确认磁盘没满、没被安全软件拦截，再重新运行安装程序。';
        Exit;
      end;
    if not SaveStringToFile(SetupOldMarker, 'ok', False) then
    begin
      Result := '安装目录写不进去。原来的程序保存在安装目录的 _setup_old 文件夹里，请确认磁盘没满、没被安全软件拦截，再重新运行安装程序。';
      Exit;
    end;
    OldBackedUp := True;
    Log('Finished a backup left half done by an interrupted setup.');
    Exit;
  end;
  if not DirExists(App + '\_internal') then
    Exit;
  { 剩下的 _setup_old 不完整，安装目录里的 _internal 才是现在在用的：清掉重新备份 }
  if DirExists(Old) and not RetireSetupOld then
  begin
    Result := '旧备份没清理干净。请重启后再安装；现在的程序没有改动。';
    Exit;
  end;
  { 上一代的标记不能留给本次备份。包括目录已删、但外部标记因锁仍在的情况。 }
  if SetupOldRetiredOutside or not ForceDirectories(Old) then
  begin
    Result := '安装目录写不进去，原来装好的程序没有改动。请确认磁盘没满、没被安全软件拦截，再重新运行安装程序。';
    Exit;
  end;
  if not RenameWithRetry(App + '\_internal', Old + '\_internal', 10) then
  begin
    DelTree(Old, True, True, True);
    Result := '助手的程序文件被占用，替换不了。请关掉助手（托盘图标右键退出）、稍等一会儿再重新运行安装程序。原来装好的程序没有改动。';
    Exit;
  end;
  if FileExists(App + '\AramHex.exe') then
    if not FileCopy(App + '\AramHex.exe', Old + '\AramHex.exe', False) then
    begin
      if RenameWithRetry(Old + '\_internal', App + '\_internal', 6) then
      begin
        DelTree(Old, True, True, True);
        Result := '安装目录写不进去，原来装好的程序没有改动。请确认磁盘没满、没被安全软件拦截，再重新运行安装程序。';
      end
      else
        Result := '安装目录写不进去。原来的程序文件保存在安装目录的 _setup_old 文件夹里，请确认磁盘没满、没被安全软件拦截，再重新运行安装程序。';
      Exit;
    end;
  if not SaveStringToFile(SetupOldMarker, 'ok', False) then
  begin
    if RenameWithRetry(Old + '\_internal', App + '\_internal', 6) then
    begin
      DelTree(Old, True, True, True);
      Result := '安装目录写不进去，原来装好的程序没有改动。请确认磁盘没满、没被安全软件拦截，再重新运行安装程序。';
    end
    else
      Result := '安装目录写不进去。原来的程序文件保存在安装目录的 _setup_old 文件夹里，请确认磁盘没满、没被安全软件拦截，再重新运行安装程序。';
    Exit;
  end;
  OldBackedUp := True;
  Log('Moved the old _internal to _setup_old.');
end;

{ 先拷回 exe，再换 _internal，最后才删备份。中间哪一步失败都把 _setup_old 原样留着，下次安装接着用。 }
{ 1.3.1：新装的 _internal 先整个改名挪到 _setup_new，不再原地删。改名要么整个成功、要么什么都没动；
  以前删到一半（有文件被占着）会留下旧 exe 配半截新 _internal，两个版本都打不开，也没有提示。 }
function SetupNewDir: String;
begin
  Result := ExpandConstant('{app}\_setup_new');
end;

procedure RestoreOldProgram;
var
  App, Old, Trash: String;
begin
  App := ExpandConstant('{app}');
  Old := SetupOldDir;
  Trash := SetupNewDir;
  if not SetupOldComplete then
    Exit;
  RestoreFailed := True;
  if DirExists(Trash) then
    DelTree(Trash, True, True, True);
  if DirExists(Trash) then
  begin
    Log('Setup did not finish; could not clear _setup_new. The previous program is kept in _setup_old.');
    Exit;
  end;
  if DirExists(App + '\_internal') then
    if not RenameWithRetry(App + '\_internal', Trash, 6) then
    begin
      Log('Setup did not finish; the new _internal is in use. The previous program is kept in _setup_old.');
      Exit;
    end;
  if FileExists(Old + '\AramHex.exe') then
    if not FileCopy(Old + '\AramHex.exe', App + '\AramHex.exe', False) then
    begin
      { 把挪开的新 _internal 放回去，安装目录和回滚前一样 }
      if DirExists(Trash) then
        RenameWithRetry(Trash, App + '\_internal', 6);
      Log('Setup did not finish; could not put back AramHex.exe. The previous program is kept in _setup_old.');
      Exit;
    end;
  if not RenameWithRetry(Old + '\_internal', App + '\_internal', 6) then
  begin
    { exe 已是旧的，安装目录里没有 _internal；_setup_old 仍完整（backup.ok 还在），下次安装照常拿它当备份 }
    Log('Setup did not finish; could not move _internal back. The previous program is kept in _setup_old.');
    Exit;
  end;
  RestoreFailed := False;
  OldBackedUp := False;
  if SetupCommitFailed and HadPreviousDisplayVersion then
    if not RegWriteStringValue(HKCU, UninstallKey, 'DisplayVersion', PreviousDisplayVersion) then
      Log('Could not restore the previous DisplayVersion after rollback.');
  { 此时 _internal 已放回，旧标记不能再用于下一次备份。 }
  RetireSetupOld;
  DelTree(Trash, True, True, True);
  Log('Setup did not finish; restored the previous program.');
end;

{ [InstallDelete] 会先清空 _internal。要是之后 AramHex.exe 还被占用、安装放弃，
  回滚恢复不了已删掉的文件，原来能用的程序就坏了。所以在删任何东西之前确认 exe 能替换，
  替换不了就直接停下，什么都不改；能替换就先把旧版挪到一边（BackupOldProgram）。 }
{ Dir 下最长的相对路径长度（RelLen 是 Dir 本身的相对路径长度）。不进联接点，不会绕圈 }
function LongestRelPath(const Dir: String; RelLen: Integer): Integer;
var
  FindRec: TFindRec;
  L: Integer;
begin
  Result := RelLen;
  if FindFirst(Dir + '\*', FindRec) then
  try
    repeat
      if (FindRec.Name <> '.') and (FindRec.Name <> '..') then
      begin
        L := RelLen + 1 + Length(FindRec.Name);
        if ((FindRec.Attributes and DirectoryAttr) <> 0) and ((FindRec.Attributes and ReparsePointAttr) = 0) then
          L := LongestRelPath(Dir + '\' + FindRec.Name, L);
        if L > Result then Result := L;
      end;
    until not FindNext(FindRec);
  finally
    FindClose(FindRec);
  end;
end;

{ 1.3.1：安装目录很深时，_setup_old\_internal\... 会超过 Windows 的路径上限：备份删不掉、以后每次安装都停在"请重启"。
  按新版（打包时算好）和装着的旧版里最长的路径，加上 _setup_old\ 的长度先算一遍，超了就在动任何文件之前停下 }
function PathsFit: Boolean;
var
  App: String;
  Deepest, L: Integer;
begin
  App := ExpandConstant('{app}');
  Deepest := {#MaxRelPath};
  if DirExists(App + '\_internal') then
  begin
    L := LongestRelPath(App + '\_internal', Length('_internal'));
    if L > Deepest then Deepest := L;
  end;
  Result := Length(AddBackslash(App)) + BackupExtra + Deepest <= MaxPathLen;
  if not Result then
    Log(Format('Install path too deep: %d + %d + %d > %d', [Length(AddBackslash(App)), BackupExtra, Deepest, MaxPathLen]));
end;

function PrepareToInstallInner: String;
var
  ExePath, RegisteredDir: String;
begin
  Result := '';
  ExePath := ExpandConstant('{app}\AramHex.exe');
  if not PathsFit then
  begin
    Result := '安装目录的路径太长，Windows 放不下备份文件。请换一个短一点的安装目录（比如 D:\AramHex）再装。原来装好的程序没有改动。';
    Exit;
  end;
  if not ForceDirectories(ExpandConstant('{app}')) then
  begin
    Result := '安装目录建不了。请确认磁盘没满、没被安全软件拦截，再重新运行安装程序。';
    Exit;
  end;
  { 首次改文件前拿锁，持有到安装结束（包括失败恢复）。拿不到不能继续 }
  Result := AcquireTransaction(True);
  if Result <> '' then Exit;
  { 上次回滚挪开、没删掉的新 _internal：已经没用了 }
  if DirExists(SetupNewDir) then
    DelTree(SetupNewDir, True, True, True);
  if FileExists(ExePath) then
  begin
    { 助手里点「立即更新」后会自己退出，先给它几秒 }
    if not WaitAramHexExeFree(ExePath, 6) then
    begin
      { 不同会话（远程桌面、切换用户）里的助手，系统的关闭程序功能管不到，按安装路径结束它 }
      CloseInstalledAramHex(ExePath);
      if not WaitAramHexExeFree(ExePath, 20) then
      begin
        Result := '海克斯大乱斗助手还在运行，文件替换不了。请在托盘图标上右键退出助手，再重新运行安装程序。原来装好的程序没有改动。';
        Exit;
      end;
    end;
  end;
  HadPreviousDisplayVersion :=
    RegQueryStringValue(HKCU, UninstallKey, 'InstallLocation', RegisteredDir) and
    (CompareText(AddBackslash(RegisteredDir), AddBackslash(ExpandConstant('{app}'))) = 0) and
    RegQueryStringValue(HKCU, UninstallKey, 'DisplayVersion', PreviousDisplayVersion);
  Result := BackupOldProgram;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := PrepareToInstallInner;
  { 停在报错页时不占着锁，另一个会话里的自动更新不用等这个窗口关掉。报错的各条路径都还没开始装文件，
    留下的只会是下次安装能接着处理的状态（见 BackupOldProgram） }
  if Result <> '' then ReleaseTransactionLock;
end;

procedure InitializeWizard;
begin
  WaitPage := CreateOutputProgressPage('正在等待', '另一个安装或自动更新正在进行，等它结束后继续（最多约 3 分钟）…');
end;

procedure DeinitializeSetup;
begin
  try
    if OldBackedUp and not InstallFinished then
    begin
      RestoreOldProgram;
      if RestoreFailed then
        SuppressibleMsgBox('安装没有完成，原来的程序也没能放回去：有文件被占用。' + #13#10 +
          '原来的程序完整保存在安装目录的 _setup_old 文件夹里，不会丢。请重启电脑后再运行一次安装程序。',
          mbError, MB_OK, IDOK);
    end;
  finally
    ReleaseTransactionLock;
  end;
end;

function InitializeUninstall: Boolean;
begin
  Result := AcquireTransaction(False) = '';
  if not Result then
    SuppressibleMsgBox('另一个安装或更新正在运行，暂时不能卸载。请稍后重试。', mbError, MB_OK, IDOK);
end;

procedure DeinitializeUninstall;
begin
  ReleaseTransactionLock;
  { 卸载过程中锁文件一直开着，[UninstallDelete] 删不掉它；放开后再删，安装目录空了就一起删掉 }
  DeleteFile(TransactionLockPath);
  RemoveDir(ExpandConstant('{app}'));
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  ExePath, Command: String;
begin
  ExePath := ExpandConstant('{app}\AramHex.exe');
  if CurUninstallStep = usUninstall then
  begin
    CloseInstalledAramHex(ExePath);
    { 1.3.1 复核：_setup_old 由 RetireSetupOld 作废后再删；外面的作废记号只在目录删干净后才删，
      删不干净的残留不会被以后的安装当成完整备份 }
    RetireSetupOld;
  end;
  if CurUninstallStep = usPostUninstall then
  begin
    if RegQueryStringValue(HKCU, RunKey, 'AramHex', Command) then
    begin
      if CompareText(Command, '"' + ExePath + '" --minimized') = 0 then
      begin
        if not RegDeleteValue(HKCU, RunKey, 'AramHex') then
          Log('Could not remove the installed AramHex startup value.');
      end;
    end;
  end;
end;

procedure LaunchInstalledAramHex;
var
  ErrorCode: Integer;
begin
  if not Exec(ExpandConstant('{app}\AramHex.exe'), '', ExpandConstant('{app}'), SW_SHOWNORMAL, ewNoWait, ErrorCode) then
    Log('Could not restart AramHex: ' + SysErrorMessage(ErrorCode));
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  { [Run] 的 Check 会在提交前计算。静默安装只在确认提交后启动；交互安装保留原来的复选框。 }
  if (CurStep = ssDone) and InstallFinished and WizardSilent then
    LaunchInstalledAramHex;
  if CurStep = ssPostInstall then
  begin
    if not InvalidateSetupOld then
    begin
      { 到 ssPostInstall 时 Inno 默认仍会返回 0，抛异常也不会撤销已安装的文件。 }
      SetupCommitFailed := True;
      Log('Setup cannot commit: the previous backup could not be retired.');
      if OldBackedUp then RestoreOldProgram;
      SuppressibleMsgBox('安装无法安全完成：旧备份不能作废。请重启电脑后再运行安装程序。',
        mbError, MB_OK, IDOK);
      Exit;
    end;
    InstallFinished := True;
    { 先作废再删：删到一半剩下的 _setup_old 不会被下次安装当成完整备份（见 RetireSetupOld） }
    if DirExists(SetupOldDir) or SetupOldRetiredOutside then
      RetireSetupOld;
    { Only a completed full installation can retire an incomplete rollback. }
    DeleteFile(ExpandConstant('{app}\update-rollback-incomplete.txt'));
    DeleteFile(ExpandConstant('{app}\update-failed.txt'));
    DelTree(ExpandConstant('{app}\_update_old'), True, True, True);
    DelTree(ExpandConstant('{app}\_update_new'), True, True, True);
    DelTree(ExpandConstant('{app}\_update_stage'), True, True, True);
    DelTree(SetupNewDir, True, True, True);
  end;
end;

function GetCustomSetupExitCode: Integer;
begin
  Result := 0;
  if SetupCommitFailed then Result := CommitFailedExitCode;
end;

procedure CurPageChanged(CurPageID: Integer);
var
  I: Integer;
begin
  if (CurPageID = wpFinished) and SetupCommitFailed then
  begin
    for I := 0 to WizardForm.RunList.Items.Count - 1 do
      WizardForm.RunList.Checked[I] := False;
    WizardForm.RunList.Visible := False;
    WizardForm.FinishedHeadingLabel.Caption := '安装未完成';
    WizardForm.FinishedLabel.Caption := '安装无法安全完成。请重启电脑后再运行安装程序。';
  end;
end;
