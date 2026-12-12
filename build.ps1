# Build HA Desktop: exe (PyInstaller) + installer (Inno Setup 6) + HTML docs.
# The venv lives in a short path because ONNX Runtime fails to load from long Windows paths.
$ErrorActionPreference = 'Stop'
$venv = "$env:LOCALAPPDATA\HADesktop\venv"
$py = "$venv\Scripts\python.exe"
if (-not (Test-Path $py)) { py -3 -m venv $venv }
& $py -m pip install -q --upgrade pip
& $py -m pip install -q -r requirements.txt pyinstaller markdown
& $py make_icon.py
& $py make_docs.py
$out = "$env:LOCALAPPDATA\HADesktop\build"
& "$venv\Scripts\pyinstaller.exe" --noconfirm --clean --windowed --name "HA Desktop" `
    --icon "$PWD\icon.ico" --add-data "$PWD\icon.png;." `
    --collect-all openwakeword --collect-submodules webview.platforms.edgechromium --collect-data webview `
    --hidden-import keyring.backends.Windows --hidden-import pystray._win32 --hidden-import satellite `
    --collect-submodules aioesphomeapi --collect-submodules zeroconf `
    --distpath "$out\dist" --workpath "$out\work" --specpath $out app.py
$iscc = @("$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe", "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe") |
    Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup 6 not found - install it from https://jrsoftware.org/isinfo.php" }
# ---- optional code signing (needed on PCs with Smart App Control turned on)
# Set HAD_SIGN_THUMBPRINT to the SHA1 thumbprint of your code signing certificate (Certum SimplySign
# shows up as a normal certificate in the Windows store while SimplySign Desktop is connected).
$thumb = $env:HAD_SIGN_THUMBPRINT
if ($thumb) {
    $signtool = Get-ChildItem "${env:ProgramFiles(x86)}\Windows Kits\10\bin" -Recurse -Filter signtool.exe -ErrorAction SilentlyContinue |
        Where-Object FullName -like '*\x64\*' | Sort-Object FullName | Select-Object -Last 1 -ExpandProperty FullName
    if (-not $signtool) { throw "signtool.exe not found - install the Windows SDK signing tools" }
    $ts = if ($env:HAD_SIGN_TIMESTAMP) { $env:HAD_SIGN_TIMESTAMP } else { "http://time.certum.pl" }
    # Smart App Control checks every exe/dll/pyd the app loads: sign everything not already signed
    $files = Get-ChildItem "$out\dist\HA Desktop" -Recurse -Include *.exe,*.dll,*.pyd |
        Where-Object { (Get-AuthenticodeSignature $_.FullName).Status -ne 'Valid' } | ForEach-Object FullName
    Write-Host "Signing $($files.Count) files…"
    for ($i = 0; $i -lt $files.Count; $i += 40) {
        $batch = $files[$i..([Math]::Min($i + 39, $files.Count - 1))]
        & $signtool sign /sha1 $thumb /fd sha256 /tr $ts /td sha256 /q @batch
        if ($LASTEXITCODE) { throw "signing failed" }
    }
    # installer + uninstaller are signed by Inno Setup through the "had" sign tool
    & $iscc /Q /DSIGN "/Shad=`"$signtool`" sign /sha1 $thumb /fd sha256 /tr $ts /td sha256 /q `$f" installer.iss
} else {
    Write-Warning "HAD_SIGN_THUMBPRINT not set: building an UNSIGNED installer (blocked by Smart App Control)"
    & $iscc /Q installer.iss
}
if ($LASTEXITCODE) { throw "Inno Setup failed" }
Write-Host "Installer written to Output\"
