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
    --hidden-import keyring.backends.Windows --hidden-import pystray._win32 `
    --distpath "$out\dist" --workpath "$out\work" --specpath $out app.py
$iscc = @("$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe", "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe") |
    Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup 6 not found - install it from https://jrsoftware.org/isinfo.php" }
& $iscc /Q installer.iss
Write-Host "Installer written to Output\"
