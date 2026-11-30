var
  PreviousFiles: TStringList;

function FileAttributes(Path: String): Integer;
  external 'GetFileAttributesW@kernel32.dll stdcall';

function OrdinaryFile(Path: String): Boolean;
var
  Attr: Integer;
  Parent: String;
begin
  Result := False;
  Attr := FileAttributes(Path);
  if (Attr = -1) or ((Attr and $410) <> 0) then Exit;
  repeat
    Parent := ExtractFileDir(Path);
    if (Parent = '') or (Parent = Path) then Break;
    Attr := FileAttributes(Parent);
    if (Attr = -1) or ((Attr and $400) <> 0) then Exit;
    Path := Parent;
  until False;
  Result := True;
end;

function MatchesFile(Path, Digest: String): Boolean;
begin
  Result := False;
  if not OrdinaryFile(Path) or (Length(Digest) <> 64) then Exit;
  try
    Result := CompareText(GetSHA256OfFile(Path), Digest) = 0;
  except
    Log('Unable to verify an old program file; retaining it.');
  end;
end;

procedure ReadPreviousInventory();
var
  Inventory, Root, Line: String;
  Index: Integer;
begin
  PreviousFiles := TStringList.Create;
  Root := ExpandConstant('{app}');
  Inventory := AddBackslash(Root) + 'xuzuo-install-files-v1.txt';
  if (CompareText(GetPreviousData('OwnedDirectory', ''), Root) = 0) and
      MatchesFile(Inventory, GetPreviousData('OwnedManifestSHA256', '')) then
  begin
    PreviousFiles.LoadFromFile(Inventory);
    Exit;
  end;
  { Older builds may supply a known release manifest. Verify its launcher first. }
  ExtractTemporaryFile('xuzuo-previous-files.txt');
  PreviousFiles.LoadFromFile(ExpandConstant('{tmp}\xuzuo-previous-files.txt'));
  for Index := 0 to PreviousFiles.Count - 1 do
  begin
    Line := PreviousFiles[Index];
    if (Copy(Line, 65, MaxInt) = '|XuzuoStudio.exe') and
        MatchesFile(AddBackslash(Root) + 'XuzuoStudio.exe', Copy(Line, 1, 64)) then Exit;
  end;
  PreviousFiles.Clear;
end;

procedure RemoveRetiredProgramFiles();
var
  Current, Names: TStringList;
  Root, Inventory, Line, Name, Path: String;
  Index: Integer;
begin
  if PreviousFiles.Count = 0 then Exit;
  Root := AddBackslash(ExpandConstant('{app}'));
  Inventory := Root + 'xuzuo-install-files-v1.txt';
  if not MatchesFile(Inventory, '{#GetSHA256OfFile(OwnedInventory)}') then Exit;
  Current := TStringList.Create;
  Names := TStringList.Create;
  try
    Current.LoadFromFile(Inventory);
    Names.Sorted := True;
    for Index := 0 to Current.Count - 1 do
      Names.Add(Lowercase(Copy(Current[Index], 66, MaxInt)));
    for Index := 0 to PreviousFiles.Count - 1 do
    begin
      Line := PreviousFiles[Index];
      Name := Copy(Line, 66, MaxInt);
      if (Copy(Line, 65, 1) = '|') and (Names.IndexOf(Lowercase(Name)) < 0) and
         ((Pos('_internal\', Name) = 1) or (Pos('native\', Name) = 1)) and
         (Pos('..\', Name) = 0) and (Pos(':', Name) = 0) then
      begin
        Path := Root + Name;
        if MatchesFile(Path, Copy(Line, 1, 64)) then
          if not DeleteFile(Path) then Log('A retired program file is in use; retaining it.');
      end;
    end;
  finally
    Names.Free;
    Current.Free;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then ReadPreviousInventory();
  if CurStep = ssPostInstall then
  begin
    RemoveRetiredProgramFiles();
    PreviousFiles.Free;
  end;
end;

procedure RegisterPreviousData(PreviousDataKey: Integer);
begin
  SetPreviousData(PreviousDataKey, 'OwnedDirectory', ExpandConstant('{app}'));
  SetPreviousData(PreviousDataKey, 'OwnedManifestSHA256', '{#GetSHA256OfFile(OwnedInventory)}');
end;
