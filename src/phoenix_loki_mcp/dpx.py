"""Pure-Python DPX header parser and sequence verifier for Phoenix / Loki outputs.

Implements a production log-DPX delivery verification contract:
- Magic: SDPX (big-endian) or XPDS (little-endian)
- Declared file size vs actual bytes, width x height
- Bit depth (10 or 16), transfer=3 & colorimetric=3 (Log) when require_log=True
- Numeric record-frame filenames matching minimum digit padding (e.g. 6, 7, or 8)
- Nucoda/Phoenix private frame number (offset 2064) == filename frame number
- BCD timecode (offsets 1920..1923) == expected timecode from private frame & FPS
- Contiguous sequence with zero gaps, duplicates, or truncated frames
- Separate detection of Loki collision-prefixed files such as `(0)00084654.dpx`
"""

from __future__ import annotations

import re
import struct
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .config import TargetSpec
from .transport import WindowsTransport, ps_quote

_COLLISION_RE = re.compile(r"^\(\d+\)\d+\.dpx$", re.IGNORECASE)


class DpxVerificationError(RuntimeError):
    """Raised when a DPX file or sequence fails structural verification."""


@dataclass
class DpxHeader:
    name: str
    path: str
    magic: str
    file_bytes: int
    declared_size: int
    width: int
    height: int
    transfer: int
    colorimetric: int
    bit_depth: int
    timecode: str
    timecode_raw: str
    frame_rate: float
    private_frame: int


def _decode_bcd(byte_val: int) -> int:
    return (((byte_val >> 4) & 0x0F) * 10) + (byte_val & 0x0F)


def expected_timecode_for_frame(frame: int, fps: float) -> str:
    fps_int = int(round(fps))
    if fps_int <= 0:
        return "00:00:00:00"
    frame_within_day = frame % (fps_int * 86400)
    ff = int(frame_within_day % fps_int)
    total_seconds = frame_within_day // fps_int
    ss = int(total_seconds % 60)
    total_minutes = total_seconds // 60
    mm = int(total_minutes % 60)
    hh = int((total_minutes // 60) % 24)
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def read_dpx_header(path: Path) -> DpxHeader:
    """Read and parse the first 2068 bytes of a DPX file."""
    stat = path.stat()
    if stat.st_size < 2068:
        raise DpxVerificationError(f"DPX file too short ({stat.st_size} bytes): {path}")

    with path.open("rb") as fh:
        hdr = fh.read(2068)
    if len(hdr) != 2068:
        raise DpxVerificationError(f"Short read on DPX header: {path}")

    magic = hdr[0:4].decode("ascii", errors="replace")
    if magic not in {"SDPX", "XPDS"}:
        raise DpxVerificationError(f"Invalid DPX magic {magic!r} in {path}")

    endian = ">" if magic == "SDPX" else "<"
    (declared_size,) = struct.unpack(endian + "I", hdr[16:20])
    (width,) = struct.unpack(endian + "I", hdr[772:776])
    (height,) = struct.unpack(endian + "I", hdr[776:780])
    transfer = hdr[801]
    colorimetric = hdr[802]
    bit_depth = hdr[803]
    # The timecode is a 32-bit word in the file's byte order: hh mm ss ff in a
    # big-endian (SDPX) file, ff ss mm hh in a little-endian (XPDS) one.
    tc_bytes = hdr[1920:1924] if endian == ">" else hdr[1920:1924][::-1]
    timecode = "{:02d}:{:02d}:{:02d}:{:02d}".format(
        _decode_bcd(tc_bytes[0]),
        _decode_bcd(tc_bytes[1]),
        _decode_bcd(tc_bytes[2]),
        _decode_bcd(tc_bytes[3]),
    )
    (frame_rate,) = struct.unpack(endian + "f", hdr[1940:1944])
    # Nucoda/Phoenix stores private frame count as little-endian UInt32 at offset 2064
    (private_frame,) = struct.unpack("<I", hdr[2064:2068])

    return DpxHeader(
        name=path.name,
        path=str(path),
        magic=magic,
        file_bytes=stat.st_size,
        declared_size=declared_size,
        width=width,
        height=height,
        transfer=transfer,
        colorimetric=colorimetric,
        bit_depth=bit_depth,
        timecode=timecode,
        timecode_raw=tc_bytes.hex(),
        frame_rate=frame_rate,
        private_frame=private_frame,
    )


def verify_dpx_folder_local(
    folder: str | Path,
    *,
    expected_bit_depth: int | None = None,
    expected_padding: int = 7,
    expected_first_frame: int | None = None,
    expected_count: int | None = None,
    require_log: bool = True,
    check_private_frame: bool = True,
    check_timecode: bool = True,
    ignore_collision_prefixed: bool = False,
    name_prefix: str = "",
) -> dict[str, Any]:
    """Verify every DPX file in a local or mounted directory."""
    root = Path(folder)
    if not root.is_dir():
        return {"ok": False, "status": "FAIL", "folder": str(root), "errors": [f"Folder not found: {root}"]}

    all_dpx = sorted(p for p in root.iterdir() if p.is_file() and p.suffix.lower() == ".dpx")
    collision_files = [p.name for p in all_dpx if _COLLISION_RE.match(p.name)]
    canonical_files = [p for p in all_dpx if not _COLLISION_RE.match(p.name)] if ignore_collision_prefixed else all_dpx

    errors: list[str] = []
    if not canonical_files:
        return {
            "ok": False,
            "status": "FAIL",
            "folder": str(root),
            "collision_files": len(collision_files),
            "errors": [f"No canonical DPX files found in {root}"],
        }

    pattern = re.compile(rf"^{re.escape(name_prefix)}(?P<frame>\d{{{expected_padding},}})\.dpx$", re.IGNORECASE)
    bad_names: list[str] = []
    parsed_pairs: list[tuple[int, Path]] = []
    for f in canonical_files:
        m = pattern.match(f.name)
        if not m:
            bad_names.append(f.name)
        else:
            parsed_pairs.append((int(m.group("frame")), f))

    if bad_names:
        errors.append(
            f"{len(bad_names)} filename(s) failed {name_prefix!r}+numeric {expected_padding}+-digit pattern; first: {bad_names[0]}"
        )

    parsed_pairs.sort(key=lambda item: item[0])
    headers: list[DpxHeader] = []
    header_errors: list[str] = []
    for frame_num, f in parsed_pairs:
        try:
            hdr = read_dpx_header(f)
            headers.append(hdr)
            if hdr.declared_size > 0 and hdr.file_bytes != hdr.declared_size:
                header_errors.append(
                    f"{f.name}: size {hdr.file_bytes} != declared {hdr.declared_size}"
                )
            if expected_bit_depth is not None and hdr.bit_depth != expected_bit_depth:
                header_errors.append(
                    f"{f.name}: bit_depth {hdr.bit_depth} != expected {expected_bit_depth}"
                )
            if require_log and (hdr.transfer != 3 or hdr.colorimetric != 3):
                header_errors.append(
                    f"{f.name}: transfer/colorimetric {hdr.transfer}/{hdr.colorimetric} != 3/3 (Log)"
                )
            if check_private_frame and hdr.private_frame != frame_num:
                header_errors.append(
                    f"{f.name}: private_frame {hdr.private_frame} != filename frame {frame_num}"
                )
            if check_timecode and hdr.frame_rate > 0:
                exp_tc = expected_timecode_for_frame(
                    hdr.private_frame if check_private_frame else frame_num, hdr.frame_rate
                )
                if hdr.timecode != exp_tc:
                    header_errors.append(
                        f"{f.name}: timecode {hdr.timecode} != expected {exp_tc} @ {hdr.frame_rate:.3f}fps"
                    )
        except DpxVerificationError as exc:
            header_errors.append(str(exc))

    if header_errors:
        errors.append(f"{len(header_errors)} header check failure(s); first 5: {header_errors[:5]}")

    frames = [frame_num for frame_num, _ in parsed_pairs]
    gaps: list[tuple[int, int]] = []
    duplicates: list[int] = []
    for idx in range(1, len(frames)):
        if frames[idx] == frames[idx - 1]:
            duplicates.append(frames[idx])
        elif frames[idx] != frames[idx - 1] + 1:
            gaps.append((frames[idx - 1], frames[idx]))

    if duplicates:
        errors.append(f"Duplicate frame numbers detected: {duplicates[:5]}")
    if gaps:
        errors.append(f"{len(gaps)} sequence gap(s) detected; first 5: {gaps[:5]}")
    if expected_count is not None and expected_count > 0 and len(frames) != expected_count:
        errors.append(f"Frame count {len(frames)} != expected {expected_count}")
    if expected_first_frame is not None and expected_first_frame >= 0 and frames:
        if frames[0] != expected_first_frame:
            errors.append(f"First frame {frames[0]} != expected {expected_first_frame}")
        if expected_count is not None and expected_count > 0:
            exp_last = expected_first_frame + expected_count - 1
            if frames[-1] != exp_last:
                errors.append(f"Last frame {frames[-1]} != expected {exp_last}")

    resolutions = sorted({f"{h.width}x{h.height}" for h in headers})
    bit_depths = sorted({h.bit_depth for h in headers})
    magics = sorted({h.magic for h in headers})
    frame_rates = sorted({round(h.frame_rate, 4) for h in headers})
    total_bytes = sum(h.file_bytes for h in headers)

    ok = len(errors) == 0
    return {
        "ok": ok,
        "status": "PASS" if ok else "FAIL",
        "folder": str(root),
        "file_count": len(frames),
        "collision_files_detected": len(collision_files),
        "first_frame": frames[0] if frames else None,
        "last_frame": frames[-1] if frames else None,
        "first_timecode": headers[0].timecode if headers else None,
        "last_timecode": headers[-1].timecode if headers else None,
        "resolutions": resolutions,
        "bit_depths": bit_depths,
        "frame_rates": frame_rates,
        "magic_values": magics,
        "total_bytes": total_bytes,
        "errors": errors,
        "sample_first_header": asdict(headers[0]) if headers else None,
    }


def verify_dpx_folder_remote(
    target: TargetSpec,
    folder: str,
    *,
    expected_bit_depth: int | None = None,
    expected_padding: int = 7,
    expected_first_frame: int | None = None,
    expected_count: int | None = None,
    require_log: bool = True,
    check_private_frame: bool = True,
    check_timecode: bool = True,
    ignore_collision_prefixed: bool = False,
    name_prefix: str = "",
) -> dict[str, Any]:
    """Run the same DPX sequence verification directly on a Windows target (Python-first, PowerShell fallback)."""
    transport = WindowsTransport(target)
    if transport.use_python():
        return transport.run_win_py(
            "verify_dpx",
            {
                "folder": folder,
                "expected_bit_depth": expected_bit_depth,
                "expected_padding": int(expected_padding),
                "expected_first_frame": expected_first_frame,
                "expected_count": expected_count,
                "require_log": bool(require_log),
                "check_private_frame": bool(check_private_frame),
                "check_timecode": bool(check_timecode),
                "ignore_collision_prefixed": bool(ignore_collision_prefixed),
                "name_prefix": name_prefix,
            },
            timeout=120,
        )
    bit_expr = str(expected_bit_depth) if expected_bit_depth is not None else "$null"
    first_expr = str(expected_first_frame) if expected_first_frame is not None else "-1"
    count_expr = str(expected_count) if expected_count is not None else "0"
    req_log = "$true" if require_log else "$false"
    chk_priv = "$true" if check_private_frame else "$false"
    chk_tc = "$true" if check_timecode else "$false"
    ign_coll = "$true" if ignore_collision_prefixed else "$false"

    script = f"""
    $folder = {ps_quote(folder)}
    $expectedBitDepth = {bit_expr}
    $expectedPadding = {int(expected_padding)}
    $expectedFirst = [int64]{first_expr}
    $expectedCount = [int]{count_expr}
    $requireLog = {req_log}
    $checkPrivateFrame = {chk_priv}
    $checkTimecode = {chk_tc}
    $ignoreCollision = {ign_coll}
    $namePrefix = [regex]::Escape({ps_quote(name_prefix)})

    if (-not (Test-Path -LiteralPath $folder -PathType Container)) {{
        $result = [ordered]@{{ ok = $false; status = 'FAIL'; folder = $folder; errors = @("Folder not found: $folder") }}
    }} else {{
        $all = @(Get-ChildItem -LiteralPath $folder -File -Filter '*.dpx' -ErrorAction Stop)
        $collisions = @($all | Where-Object {{ $_.Name -match '^\\(\\d+\\)\\d+\\.dpx$' }})
        $files = if ($ignoreCollision) {{ @($all | Where-Object {{ $_.Name -notmatch '^\\(\\d+\\)\\d+\\.dpx$' }}) }} else {{ $all }}
        $errors = New-Object System.Collections.Generic.List[string]
        if ($files.Count -eq 0) {{
            $errors.Add("No canonical DPX files found in $folder")
            $result = [ordered]@{{ ok = $false; status = 'FAIL'; folder = $folder; file_count = 0; collision_files_detected = $collisions.Count; errors = @($errors) }}
        }} else {{
            $pattern = '^' + $namePrefix + '(?<frame>\\d{{' + $expectedPadding + ',}})\\.dpx$'
            $badNames = @($files | Where-Object {{ $_.Name -notmatch $pattern }})
            if ($badNames.Count -gt 0) {{
                $errors.Add("$($badNames.Count) filename(s) failed numeric $expectedPadding+-digit pattern; first: $($badNames[0].Name)")
            }}
            $validFiles = @($files | Where-Object {{ $_.Name -match $pattern }} | Sort-Object {{ [void]($_.Name -match $pattern); [int64]$Matches['frame'] }})
            $headerErrors = New-Object System.Collections.Generic.List[string]
            $frames = New-Object System.Collections.Generic.List[int64]
            $resSet = @{{}}; $depthSet = @{{}}; $magicSet = @{{}}; $fpsSet = @{{}}
            [int64]$totalBytes = 0
            $firstTc = $null; $lastTc = $null
            $hdr = New-Object byte[] 2068

            foreach ($f in $validFiles) {{
                [void]($f.Name -match $pattern); $frameNum = [int64]$Matches['frame']
                $frames.Add($frameNum)
                $totalBytes += $f.Length
                if ($f.Length -lt 2068) {{
                    $headerErrors.Add("$($f.Name): too short ($($f.Length) bytes)")
                    continue
                }}
                $fs = [IO.File]::Open($f.FullName, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
                try {{ $read = $fs.Read($hdr, 0, 2068) }} finally {{ $fs.Dispose() }}
                if ($read -ne 2068) {{ $headerErrors.Add("$($f.Name): short header read"); continue }}
                $magic = [Text.Encoding]::ASCII.GetString($hdr, 0, 4)
                if ($magic -ne 'SDPX' -and $magic -ne 'XPDS') {{
                    $headerErrors.Add("$($f.Name): invalid magic $magic")
                    continue
                }}
                $magicSet[$magic] = $true
                $be = ($magic -eq 'SDPX')
                $readU32 = {{
                    param([int]$off)
                    $b = [byte[]]@($hdr[$off], $hdr[$off+1], $hdr[$off+2], $hdr[$off+3])
                    if ($be -eq [BitConverter]::IsLittleEndian) {{ [Array]::Reverse($b) }}
                    [BitConverter]::ToUInt32($b, 0)
                }}
                $readF32 = {{
                    param([int]$off)
                    $b = [byte[]]@($hdr[$off], $hdr[$off+1], $hdr[$off+2], $hdr[$off+3])
                    if ($be -eq [BitConverter]::IsLittleEndian) {{ [Array]::Reverse($b) }}
                    [BitConverter]::ToSingle($b, 0)
                }}
                $declSize = & $readU32 16
                $w = & $readU32 772
                $h = & $readU32 776
                $resSet["$($w)x$($h)"] = $true
                $xfer = $hdr[801]; $col = $hdr[802]; $bd = $hdr[803]
                $depthSet[[int]$bd] = $true
                $fps = & $readF32 1940
                $fpsSet[[math]::Round($fps, 4)] = $true
                $privFrame = [int64][BitConverter]::ToUInt32($hdr, 2064)
                $bcd = {{ param([byte]$v) ((($v -shr 4) -band 0x0F) * 10) + ($v -band 0x0F) }}
                $tcb = if ($be) {{ @($hdr[1920], $hdr[1921], $hdr[1922], $hdr[1923]) }} else {{ @($hdr[1923], $hdr[1922], $hdr[1921], $hdr[1920]) }}
                $tc = '{{0:D2}}:{{1:D2}}:{{2:D2}}:{{3:D2}}' -f (& $bcd $tcb[0]), (& $bcd $tcb[1]), (& $bcd $tcb[2]), (& $bcd $tcb[3])
                if ($null -eq $firstTc) {{ $firstTc = $tc }}
                $lastTc = $tc

                if ($declSize -gt 0 -and $f.Length -ne $declSize) {{
                    $headerErrors.Add("$($f.Name): size $($f.Length) != declared $declSize")
                }}
                if ($null -ne $expectedBitDepth -and $bd -ne $expectedBitDepth) {{
                    $headerErrors.Add("$($f.Name): bit_depth $bd != expected $expectedBitDepth")
                }}
                if ($requireLog -and ($xfer -ne 3 -or $col -ne 3)) {{
                    $headerErrors.Add("$($f.Name): transfer/colorimetric $xfer/$col != 3/3")
                }}
                if ($checkPrivateFrame -and $privFrame -ne $frameNum) {{
                    $headerErrors.Add("$($f.Name): private_frame $privFrame != filename $frameNum")
                }}
                if ($checkTimecode -and $fps -gt 0) {{
                    $fpsInt = [int][math]::Round($fps)
                    $fRef = if ($checkPrivateFrame) {{ $privFrame }} else {{ $frameNum }}
                    $fDay = $fRef % ([int64]$fpsInt * 86400)
                    $ff = [int]($fDay % $fpsInt)
                    $sec = [math]::Floor($fDay / $fpsInt)
                    $ss = [int]($sec % 60)
                    $min = [math]::Floor($sec / 60)
                    $mm = [int]($min % 60)
                    $hh = [int]([math]::Floor($min / 60) % 24)
                    $expTc = '{{0:D2}}:{{1:D2}}:{{2:D2}}:{{3:D2}}' -f $hh, $mm, $ss, $ff
                    if ($tc -ne $expTc) {{
                        $headerErrors.Add("$($f.Name): timecode $tc != expected $expTc")
                    }}
                }}
            }}
            if ($headerErrors.Count -gt 0) {{
                $errors.Add("$($headerErrors.Count) header check failure(s); first 5: " + (($headerErrors | Select-Object -First 5) -join ' | '))
            }}
            for ($i = 1; $i -lt $frames.Count; $i++) {{
                if ($frames[$i] -ne ($frames[$i-1] + 1)) {{
                    $errors.Add("Sequence gap/duplicate between $($frames[$i-1]) and $($frames[$i])")
                    break
                }}
            }}
            if ($expectedCount -gt 0 -and $frames.Count -ne $expectedCount) {{
                $errors.Add("Frame count $($frames.Count) != expected $expectedCount")
            }}
            if ($expectedFirst -ge 0 -and $frames.Count -gt 0) {{
                if ($frames[0] -ne $expectedFirst) {{ $errors.Add("First frame $($frames[0]) != expected $expectedFirst") }}
                if ($expectedCount -gt 0) {{
                    $expLast = $expectedFirst + $expectedCount - 1
                    if ($frames[$frames.Count - 1] -ne $expLast) {{ $errors.Add("Last frame $($frames[$frames.Count - 1]) != expected $expLast") }}
                }}
            }}
            $ok = ($errors.Count -eq 0)
            $result = [ordered]@{{
                ok = $ok
                status = if ($ok) {{ 'PASS' }} else {{ 'FAIL' }}
                folder = $folder
                file_count = $frames.Count
                collision_files_detected = $collisions.Count
                first_frame = if ($frames.Count -gt 0) {{ $frames[0] }} else {{ $null }}
                last_frame = if ($frames.Count -gt 0) {{ $frames[$frames.Count - 1] }} else {{ $null }}
                first_timecode = $firstTc
                last_timecode = $lastTc
                resolutions = @($resSet.Keys | Sort-Object)
                bit_depths = @($depthSet.Keys | Sort-Object)
                frame_rates = @($fpsSet.Keys | Sort-Object)
                magic_values = @($magicSet.Keys | Sort-Object)
                total_bytes = $totalBytes
                errors = @($errors)
            }}
        }}
    }}
    """
    return transport.run_powershell_json(script, timeout=180)
