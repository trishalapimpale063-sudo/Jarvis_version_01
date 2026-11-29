"""
core/winrt_bridge.py — Windows' own OCR and "what is playing" APIs, with no extra pip packages.

Windows ships a good OCR engine (Windows.Media.Ocr) and a media-session API (the one behind the
volume-flyout player). Both are WinRT, which Windows PowerShell 5.1 can call directly, so JARVIS gets
    * text with exact word positions from any picture — offline, no API key, no quota;
    * the real title / artist / playing-or-paused state of Spotify, Chrome, Edge, YouTube apps …
A short PowerShell process is started per call (about a second) rather than kept alive, so nothing
sits in the user's RAM between requests.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import queue
import subprocess
import tempfile
import threading
import time

_WIN = platform.system() == "Windows"
_NOWIN: dict = {"creationflags": subprocess.CREATE_NO_WINDOW} if _WIN else {}

_COMMON = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$script:asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $type) { $t = $script:asTask.MakeGenericMethod($type).Invoke($null, @($op)); $t.Wait(); $t.Result }
"""

_OCR_PS = "param([string]$Path)\n" + _COMMON + r"""
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType=WindowsRuntime]
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) { '{"lines":[],"error":"no OCR language installed"}'; exit 0 }
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($Path)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$res = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
$lines = @(foreach ($l in $res.Lines) {
    $words = @(foreach ($w in $l.Words) { $r = $w.BoundingRect
        @{ t = $w.Text; x = [int]$r.X; y = [int]$r.Y; w = [int]$r.Width; h = [int]$r.Height } })
    @{ t = $l.Text; w = $words } })
$stream.Dispose()
@{ lines = $lines; lang = $engine.RecognizerLanguage.LanguageTag } | ConvertTo-Json -Depth 6 -Compress
"""

# The same OCR, but as one PowerShell that stays up while JARVIS is actively reading the screen. Starting PowerShell
# and loading WinRT costs over a second per look (far more when RAM is full); recognising a crop costs a fraction of it.
_OCR_SERVER_PS = _COMMON + r"""
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType=WindowsRuntime]
[Console]::InputEncoding = New-Object Text.UTF8Encoding($false)
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
while ($true) {
    $path = [Console]::In.ReadLine()
    if ($null -eq $path) { break }
    try {
        if ($null -eq $engine) { throw 'no OCR language installed' }
        $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
        $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $res = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
        $lines = @(foreach ($l in $res.Lines) {
            $words = @(foreach ($w in $l.Words) { $r = $w.BoundingRect
                @{ t = $w.Text; x = [int]$r.X; y = [int]$r.Y; w = [int]$r.Width; h = [int]$r.Height } })
            @{ t = $l.Text; w = $words } })
        $bmp.Dispose(); $stream.Dispose()
        $json = @{ lines = $lines } | ConvertTo-Json -Depth 6 -Compress
    } catch { $json = '{"lines":[],"error":"recognise failed"}' }
    [Console]::Out.WriteLine($json)
    [Console]::Out.Flush()
}
"""

_MEDIA_PS = _COMMON + r"""
$null = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager, Windows.Media.Control, ContentType=WindowsRuntime]
$mgr = Await ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager])
$items = @(foreach ($s in $mgr.GetSessions()) {
    $title = ''; $artist = ''
    try { $p = Await ($s.TryGetMediaPropertiesAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties]); $title = $p.Title; $artist = $p.Artist } catch {}
    $info = $s.GetPlaybackInfo(); $tl = $s.GetTimelineProperties()
    @{ app = $s.SourceAppUserModelId; title = $title; artist = $artist; status = [string]$info.PlaybackStatus
       pos = [math]::Round($tl.Position.TotalSeconds, 1); end = [math]::Round($tl.EndTime.TotalSeconds, 1) } })
ConvertTo-Json -InputObject $items -Depth 3 -Compress
"""


# Windows can render PDF pages itself (Windows.Data.Pdf). Each page is drawn and read with the same OCR as the screen,
# so a PDF can be read with no extra Python package, including scanned ones that contain no text at all.
_PDF_PS = "param([string]$Path, [int]$MaxPages = 40)\n" + _COMMON + r"""
try {
    $script:asAction = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction' })[0]
    function AwaitAction($op) { $t = $script:asAction.Invoke($null, @($op)); $t.Wait() }
    $null = [Windows.Data.Pdf.PdfDocument, Windows.Data.Pdf, ContentType=WindowsRuntime]
    $null = [Windows.Data.Pdf.PdfPageRenderOptions, Windows.Data.Pdf, ContentType=WindowsRuntime]
    $null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
    $null = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
    $null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType=WindowsRuntime]
    $null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    if ($null -eq $engine) { throw 'no OCR language installed' }
    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($Path)) ([Windows.Storage.StorageFile])
    $doc = Await ([Windows.Data.Pdf.PdfDocument]::LoadFromFileAsync($file)) ([Windows.Data.Pdf.PdfDocument])
    $total = [int]$doc.PageCount
    $n = [Math]::Min($total, $MaxPages)
    $pages = New-Object System.Collections.ArrayList
    for ($i = 0; $i -lt $n; $i++) {
        $page = $doc.GetPage($i)
        $opt = [Windows.Data.Pdf.PdfPageRenderOptions]::new()
        $opt.DestinationWidth = 1800
        $stream = [Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
        AwaitAction ($page.RenderToStreamAsync($stream, $opt))
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $res = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
        $null = $pages.Add((@(foreach ($l in $res.Lines) { $l.Text }) -join "`n"))
        $page.Dispose(); $stream.Dispose()
    }
    @{ pages = @($pages); count = $total } | ConvertTo-Json -Depth 3 -Compress
} catch {
    $why = [string]$_.Exception.GetBaseException().Message
    if ($why -match 'HRESULT|0x8|Unspecified|parameter is incorrect' -or -not $why) { $why = 'it is not a valid PDF, or it is damaged or password-protected' }
    @{ pages = @(); count = 0; error = $why } | ConvertTo-Json -Depth 3 -Compress
}
"""


def pdf_text(path: str, max_pages: int = 40, timeout: float = 150.0) -> dict:
    """-> {'pages': [text of each page read], 'count': pages in the file, 'error': ''}. Never raises."""
    empty = {"pages": [], "count": 0, "error": ""}
    if not _WIN:
        return {**empty, "error": "only available on Windows"}
    try:
        raw = _run(_PDF_PS, os.path.abspath(path), str(int(max_pages)), timeout=timeout)
        start = raw.find("{")
        data = json.loads(raw[start:]) if start >= 0 else {}
    except subprocess.TimeoutExpired:
        return {**empty, "error": "reading the PDF took too long"}
    except Exception as e:
        return {**empty, "error": f"{type(e).__name__}: {str(e)[:120]}"}
    pages = data.get("pages") or []
    if isinstance(pages, str):
        pages = [pages]
    return {"pages": [str(p) for p in pages], "count": int(data.get("count") or 0), "error": str(data.get("error") or "")}


def _script(body: str) -> str:
    name = f"jarvis_{hashlib.sha1(body.encode('utf-8')).hexdigest()[:12]}.ps1"
    path = os.path.join(tempfile.gettempdir(), name)
    if not os.path.exists(path):
        tmp = path + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8-sig") as f:
            f.write(body)
        os.replace(tmp, path)
    return path


def _run(body: str, *args: str, timeout: float = 15.0) -> str:
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", _script(body), *args],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, **_NOWIN)
    return (r.stdout or "").strip()


class _OcrServer:
    """One warm OCR process, used only while screen reading is active: it exits after 90 idle seconds to give the RAM back."""

    IDLE_SECONDS = 90.0

    def __init__(self):
        self._p = None
        self._q: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._last = 0.0
        self._watching = False

    def _alive(self) -> bool:
        return self._p is not None and self._p.poll() is None

    def _start(self) -> None:
        self._q = queue.Queue()
        p = subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", _script(_OCR_SERVER_PS)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             encoding="utf-8", errors="replace", bufsize=1, **_NOWIN)
        self._p = p
        q = self._q

        def reader():
            try:
                for line in p.stdout:
                    q.put(line)
            except Exception:
                pass
            q.put(None)
        threading.Thread(target=reader, daemon=True, name="OcrServerReader").start()
        if not self._watching:
            self._watching = True
            threading.Thread(target=self._watch_idle, daemon=True, name="OcrServerIdle").start()

    def _watch_idle(self) -> None:
        while True:
            time.sleep(15.0)
            with self._lock:
                if not self._alive():
                    self._watching = False
                    return
                if time.monotonic() - self._last > self.IDLE_SECONDS:
                    self._stop()
                    self._watching = False
                    return

    def _stop(self) -> None:
        p, self._p = self._p, None
        if p is not None:
            try:
                p.kill()
            except Exception:
                pass

    def recognize(self, path: str, timeout: float) -> list[dict]:
        with self._lock:
            starting = not self._alive()
            if starting:
                self._start()
            self._last = time.monotonic()
            self._p.stdin.write(path + "\n")
            self._p.stdin.flush()
            try:
                line = self._q.get(timeout=timeout + (30.0 if starting else 0.0))
            except queue.Empty:
                self._stop()
                raise TimeoutError("OCR server did not answer")
            self._last = time.monotonic()
            if line is None:
                self._stop()
                raise RuntimeError("OCR server stopped")
            data = json.loads(line.lstrip("﻿").strip() or "{}")
            if data.get("error"):
                raise RuntimeError(str(data["error"]))
            return list(data.get("lines") or [])


_SERVER = _OcrServer()


def ocr_file(path: str, timeout: float = 15.0) -> list[dict]:
    """-> [{'t': line text, 'w': [{'t','x','y','w','h'} …]}] in the image's own pixels. [] on any failure."""
    if not _WIN:
        return []
    try:
        return _SERVER.recognize(os.path.abspath(path), min(timeout, 10.0))
    except Exception as e:
        print(f"[OCR] warm reader unavailable ({type(e).__name__}: {str(e)[:80]}); using a one-off read")
    try:
        try:
            raw = _run(_OCR_PS, os.path.abspath(path), timeout=timeout)
        except subprocess.TimeoutExpired:                 # PowerShell can start very slowly when memory is nearly full
            print("[OCR] slow start, trying once more")
            raw = _run(_OCR_PS, os.path.abspath(path), timeout=timeout + 15.0)
        data = json.loads(raw or "{}")
        if data.get("error"):
            print(f"[OCR] {data['error']}")
        return list(data.get("lines") or [])
    except Exception as e:
        print(f"[OCR] failed: {type(e).__name__}: {str(e)[:120]}")
        return []


def media_sessions(timeout: float = 10.0) -> list[dict]:
    """-> [{'app','title','artist','status','pos','end'}]. status: Playing | Paused | Stopped | Closed | Changing."""
    if not _WIN:
        return []
    try:
        data = json.loads(_run(_MEDIA_PS, timeout=timeout) or "[]")
        return [data] if isinstance(data, dict) else list(data or [])
    except Exception as e:
        print(f"[Media] session read failed: {type(e).__name__}: {str(e)[:120]}")
        return []
