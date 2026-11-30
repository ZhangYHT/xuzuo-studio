using Xuzuo.Desktop;

internal static class FolderImportChecks
{
    internal static void Verify()
    {
        var temporary = Directory.CreateTempSubdirectory("xuzuo-folder-import-");
        try
        {
            string first = Path.Combine(temporary.FullName, "甲", "攻略");
            string second = Path.Combine(temporary.FullName, "乙", "攻略");
            string nested = Path.Combine(first, "子目录");
            Directory.CreateDirectory(nested);
            Directory.CreateDirectory(second);
            byte[] png = Convert.FromBase64String(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/mWoAAAAASUVORK5CYII=");
            File.WriteAllBytes(Path.Combine(nested, "封面.data"), png);
            File.WriteAllBytes(Path.Combine(second, "无后缀"), png);
            File.WriteAllText(Path.Combine(nested, "损坏素材.png"), "server should report the rejected image");
            File.WriteAllText(Path.Combine(nested, "备注.txt"), "ordinary text should not count as an asset");

            var entries = MainWindow.FilesIn(first).Concat(MainWindow.FilesIn(second))
                .ToDictionary(file => file.Name, file => file.Path);
            if (entries.Count != 3 || entries.GetValueOrDefault("攻略/子目录/封面.data") != Path.Combine(nested, "封面.data") ||
                entries.GetValueOrDefault("攻略/子目录/损坏素材.png") != Path.Combine(nested, "损坏素材.png") ||
                entries.GetValueOrDefault("攻略/无后缀") != Path.Combine(second, "无后缀"))
                throw new InvalidOperationException("Folder import must preserve source names and folder hierarchy while accepting content-detected media.");
        }
        finally
        {
            temporary.Delete(recursive: true);
        }
    }
}
