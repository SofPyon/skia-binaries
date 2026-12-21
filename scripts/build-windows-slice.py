#!/usr/bin/env python3
"""Builds a Windows static library slice (windows-arm64 or windows-x64) of Skia + HarfBuzz.

Invoked by scripts/build-slice.sh on Windows hosts. Uses clang-cl (or MSVC when LLVM is
unavailable) with the dynamic release CRT (/MD) and SK_C_API defined empty so static archives
export plain C symbols without dllimport/dllexport decoration. Raster-only (no GL/Vulkan/D3D/
Dawn/ANGLE), using DirectWrite for font discovery and XPS for document support required by
mono/skia's C API on Windows.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from urllib.request import urlopen
import zipfile

ROOT_DIR = Path(__file__).resolve().parent.parent
WORK_DIR = ROOT_DIR / "work"
SKIA_DIR = WORK_DIR / "skia"

VALID_SLICES = {
    "windows-arm64": ("arm64", "arm64", 0xAA64, "aarch64"),
    "windows-x64": ("x64", "amd64", 0x8664, "x86_64"),
}

EXPECTED_SKIA_SYMBOLS = [
    "sk_canvas_draw_path",
    "sk_pathop_op",
    "sk_surface_new_raster",
    "skb_contourmeasureiter_new",
    "skb_contourmeasure_get_length",
]

SMOKE_SOURCE = r"""
#include "include/c/sk_canvas.h"
#include "include/c/sk_paint.h"
#include "include/c/sk_path.h"
#include "include/c/sk_pathbuilder.h"
#include "include/c/sk_surface.h"
#include "include/c/sk_document.h"
#include "include/c/sk_typeface.h"
#include "include/skb/skb_contourmeasure.h"
#include "hb.h"
#include <math.h>
#include <stdio.h>
int main(void) {
  sk_imageinfo_t info = {0, 4, 4, RGBA_8888_SK_COLORTYPE, PREMUL_SK_ALPHATYPE};
  sk_surface_t* surface = sk_surface_new_raster(&info, 0, 0);
  sk_canvas_t* canvas = sk_surface_get_canvas(surface);
  sk_pathbuilder_t* builder = sk_pathbuilder_new();
  sk_rect_t rect = {0, 0, 100, 50};
  sk_pathbuilder_add_rect(builder, &rect, CW_SK_PATH_DIRECTION);
  sk_pathbuilder_move_to(builder, 200, 0);
  sk_pathbuilder_line_to(builder, 250, 50);
  sk_path_t* path = sk_pathbuilder_detach_path(builder);
  sk_pathbuilder_delete(builder);
  sk_pathmeasure_t* measure = sk_pathmeasure_new_with_path(path, false, 1);
  skb_contourmeasureiter_t* iter = skb_contourmeasureiter_new(path, false, 1);
  bool measure_on_contour = sk_pathmeasure_get_length(measure) > 0;
  int failed = 0;
  skb_contourmeasure_t* contour;
  while ((contour = skb_contourmeasureiter_next(iter)) != NULL) {
    if (!measure_on_contour ||
        fabsf(skb_contourmeasure_get_length(contour) - sk_pathmeasure_get_length(measure)) > 1e-4f) {
      fprintf(stderr, "skb_contourmeasure and sk_pathmeasure disagree on a contour\n");
      failed = 1;
    }
    measure_on_contour = measure_on_contour && sk_pathmeasure_next_contour(measure);
    skb_contourmeasure_unref(contour);
  }
  if (measure_on_contour) {
    fprintf(stderr, "sk_pathmeasure found more contours than skb_contourmeasureiter\n");
    failed = 1;
  }
  skb_contourmeasureiter_delete(iter);
  sk_pathmeasure_destroy(measure);
  sk_paint_t* paint = sk_paint_new();
  sk_canvas_draw_path(canvas, path, paint);
  sk_pathop_op(path, path, UNION_SK_PATHOP, path);
  sk_fontmgr_t* fontmgr = sk_fontmgr_create_default();
  hb_buffer_t* buffer = hb_buffer_create();
  hb_buffer_destroy(buffer);
  sk_fontmgr_unref(fontmgr);
  sk_paint_delete(paint);
  sk_path_delete(path);
  sk_surface_unref(surface);
  return failed ? 1 : 0;
}
"""


def die(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def ensure_gn_and_ninja() -> tuple[Path, Path]:
    """Ensures gn.exe and ninja.exe are available.

    CIPD publishes Windows binaries for windows-amd64 only; on Windows on ARM64 they run
    transparently under emulation. Kept under work/gn/windows-amd64 so the pinned revision
    matches bin/fetch-gn and never clashes with non-Windows binaries.
    """
    tool_dir = WORK_DIR / "gn" / "windows-amd64"
    tool_dir.mkdir(parents=True, exist_ok=True)

    gn_path = tool_dir / "gn.exe"
    if not gn_path.is_file():
        fetch_gn = SKIA_DIR / "bin" / "fetch-gn"
        if not fetch_gn.is_file():
            die(f"{fetch_gn} not found - run scripts/fetch.sh first")
        m = re.search(r"rev\s*=\s*'([0-9a-f]{40})'", fetch_gn.read_text(encoding="utf-8"))
        if not m:
            die(f"cannot read gn revision from {fetch_gn}")
        rev = m.group(1)
        url = f"https://chrome-infra-packages.appspot.com/dl/gn/gn/windows-amd64/+/git_revision:{rev}"
        print(f"== Fetching gn.exe ({rev[:12]}) ==", flush=True)
        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "gn.zip"
            zpath.write_bytes(urlopen(url).read())
            with zipfile.ZipFile(zpath) as zf:
                zf.extract("gn.exe", tool_dir)

    ninja_path = tool_dir / "ninja.exe"
    if not ninja_path.is_file():
        found_ninja = shutil.which("ninja") or shutil.which("ninja.exe")
        if found_ninja:
            ninja_path = Path(found_ninja)
        else:
            fetch_ninja = SKIA_DIR / "bin" / "fetch-ninja"
            ver = "version:2@1.12.1.chromium.4"
            if fetch_ninja.is_file():
                m = re.search(r"version\s*=\s*'([^']+)'", fetch_ninja.read_text(encoding="utf-8"))
                if m:
                    ver = f"version:{m.group(1)}"
            url = f"https://chrome-infra-packages.appspot.com/dl/infra/3pp/tools/ninja/windows-amd64/+/{ver}"
            print(f"== Fetching ninja.exe ({ver}) ==", flush=True)
            with tempfile.TemporaryDirectory() as tmp:
                zpath = Path(tmp) / "ninja.zip"
                zpath.write_bytes(urlopen(url).read())
                with zipfile.ZipFile(zpath) as zf:
                    zf.extract("ninja.exe", tool_dir)

    return gn_path, ninja_path


def find_vs_installation(gn_cpu: str) -> Path:
    vswhere = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / (
        r"Microsoft Visual Studio\Installer\vswhere.exe"
    )
    if not vswhere.is_file():
        die(f"vswhere.exe not found at {vswhere}")
    component_order = (
        ["Microsoft.VisualStudio.Component.VC.Tools.ARM64", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64"]
        if gn_cpu == "arm64"
        else ["Microsoft.VisualStudio.Component.VC.Tools.x86.x64"]
    )
    for comp in component_order:
        out = subprocess.check_output(
            [str(vswhere), "-latest", "-products", "*", "-requires", comp, "-property", "installationPath"],
            text=True,
        ).strip()
        if out and (Path(out) / "VC" / "Tools" / "MSVC").is_dir():
            return Path(out)
    out = subprocess.check_output(
        [str(vswhere), "-latest", "-products", "*", "-property", "installationPath"],
        text=True,
    ).strip()
    if out and (Path(out) / "VC" / "Tools" / "MSVC").is_dir():
        return Path(out)
    die("Visual Studio with C++ build tools not found")
    raise AssertionError("unreachable")


def find_win_sdk() -> Path:
    sdk_root = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / r"Windows Kits\10"
    if not (sdk_root / "Include").is_dir():
        die(f"Windows 10/11 SDK not found at {sdk_root}")
    return sdk_root


def find_clang_win(vs_root: Path) -> Path | None:
    candidates: list[Path] = []
    if env_llvm := os.environ.get("LLVM_DIR"):
        candidates.append(Path(env_llvm))
    candidates.extend(
        [
            Path(r"C:\Program Files\LLVM"),
            vs_root / r"VC\Tools\Llvm\ARM64",
            vs_root / r"VC\Tools\Llvm\x64",
            vs_root / r"VC\Tools\Llvm",
        ]
    )
    for root in candidates:
        if (root / "bin" / "clang-cl.exe").is_file() and (root / "lib" / "clang").is_dir():
            return root
    return None


def find_librarian(clang_win: Path | None, vs_root: Path) -> tuple[list[str], str]:
    if clang_win and (clang_win / "bin" / "lld-link.exe").is_file():
        return [str(clang_win / "bin" / "lld-link.exe"), "/lib", "/nologo"], "lld-link"
    if lld := shutil.which("lld-link"):
        return [lld, "/lib", "/nologo"], "lld-link"
    vc_tools = sorted((vs_root / r"VC\Tools\MSVC").glob("*"))
    if vc_tools:
        latest = vc_tools[-1]
        for host in ("Hostarm64", "Hostx64", "Hostx86"):
            for target in ("arm64", "x64", "x86"):
                lib_exe = latest / "bin" / host / target / "lib.exe"
                if lib_exe.is_file():
                    return [str(lib_exe), "/nologo"], "lib.exe"
    die("neither lld-link.exe nor lib.exe found")
    raise AssertionError("unreachable")


def split_win_cmdline(cmd: str) -> list[str]:
    """Splits a ninja compdb command line on Windows without consuming backslashes."""
    tokens = shlex.split(cmd, posix=False)
    cleaned: list[str] = []
    for tok in tokens:
        if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"':
            cleaned.append(tok[1:-1])
        else:
            cleaned.append(tok)
    return cleaned


def compile_capi_wrappers(out_subdir: str, ninja_path: Path, lib_cmd: list[str]) -> None:
    sources = sorted((ROOT_DIR / "capi" / "src").glob("*.cpp"))
    out_dir = SKIA_DIR / out_subdir
    archive = out_dir / "skb_capi.lib"
    archive.unlink(missing_ok=True)
    if not sources:
        return

    compdb_raw = subprocess.check_output(
        [str(ninja_path), "-C", out_subdir, "-t", "compdb"],
        cwd=str(SKIA_DIR),
        text=True,
    )
    entries = json.loads(compdb_raw)
    ref_norm = os.path.normpath("../../src/c/sk_path.cpp").lower()
    entry = next(
        (e for e in entries if os.path.normpath(e["file"]).lower() == ref_norm),
        None,
    )
    if entry is None:
        die(f"ninja -t compdb in {out_dir}: no entry for ../../src/c/sk_path.cpp")

    base_cmd = split_win_cmdline(entry["command"])
    cwd = Path(entry["directory"])
    if not cwd.is_absolute():
        cwd = SKIA_DIR / cwd

    objects: list[str] = []
    for source in sources:
        obj = out_dir / (source.stem + ".obj")
        args: list[str] = []
        i = 0
        replaced_input = False
        replaced_output = False
        while i < len(base_cmd):
            arg = base_cmd[i]
            low = arg.lower()
            if low in ("/showincludes", "-showincludes"):
                i += 1
                continue
            if arg in ("-MF", "-MT", "-MQ"):
                i += 2
                continue
            if arg in ("-MD", "-MMD", "-MP") or arg.startswith(("-MF", "-MT", "-MQ")):
                i += 1
                continue
            if low.startswith("/fo"):
                args.append(f"/Fo{obj}")
                replaced_output = True
                i += 1
                continue
            if arg == "-o":
                args.extend(["-o", str(obj)])
                replaced_output = True
                i += 2
                continue
            if os.path.normpath(arg).lower() == ref_norm:
                args.append(str(source))
                replaced_input = True
                i += 1
                continue
            args.append(arg)
            i += 1

        if not replaced_input or not replaced_output:
            die(f"cannot replace input/output in compdb command for sk_path.cpp: {base_cmd}")

        args.append(f"-I{ROOT_DIR / 'capi'}")
        print(f"== Compiling {source.name} ==", flush=True)
        subprocess.run(args, cwd=str(cwd), check=True)
        objects.append(str(obj))

    subprocess.run([*lib_cmd, f"/out:{archive}", *objects], check=True)


def iter_ar_members(lib_path: Path):
    """Yields (name, payload_bytes) for each member of a COFF .lib archive."""
    data = lib_path.read_bytes()
    if not data.startswith(b"!<arch>\n"):
        die(f"{lib_path} is not a COFF archive")
    pos = 8
    longnames = b""
    while pos + 60 <= len(data):
        hdr = data[pos : pos + 60]
        if hdr[58:60] != b"`\n":
            break
        raw_name = hdr[0:16].decode("latin1").strip()
        size = int(hdr[48:58].decode("ascii").strip())
        body_start = pos + 60
        body = data[body_start : body_start + size]
        pos = body_start + size + (size & 1)
        if raw_name == "//":
            longnames = body
            continue
        if raw_name == "/":
            yield ("/", body)
            continue
        if raw_name.startswith("/") and raw_name[1:].isdigit():
            off = int(raw_name[1:])
            end = longnames.find(b"\x00", off)
            if end < 0:
                end = longnames.find(b"\n", off)
            name = longnames[off:end].decode("latin1", errors="replace") if end >= 0 else raw_name
        else:
            name = raw_name.rstrip("/")
        yield (name, body)


def archive_symbols(lib_path: Path) -> set[str]:
    """Reads exported symbol names from the COFF archive's first/second linker member."""
    syms: set[str] = set()
    first_seen = False
    for name, body in iter_ar_members(lib_path):
        if name != "/":
            break
        if not first_seen:
            first_seen = True
            if len(body) < 4:
                continue
            count = struct.unpack_from(">I", body, 0)[0]
            str_off = 4 + 4 * count
            for raw in body[str_off:].split(b"\x00"):
                if raw:
                    syms.add(raw.decode("latin1", errors="replace"))
        else:
            if len(body) < 4:
                continue
            num_members = struct.unpack_from("<I", body, 0)[0]
            off = 4 + 4 * num_members
            if off + 4 > len(body):
                continue
            num_syms = struct.unpack_from("<I", body, off)[0]
            str_off = off + 4 + 2 * num_syms
            for raw in body[str_off:].split(b"\x00"):
                if raw:
                    syms.add(raw.decode("latin1", errors="replace"))
            break
    return syms


def archive_coff_machine(lib_path: Path) -> int | None:
    """Returns the COFF Machine field of the first object file in a .lib archive."""
    for name, body in iter_ar_members(lib_path):
        if name == "/" or len(body) < 20:
            continue
        machine, num_sections = struct.unpack_from("<HH", body, 0)
        if machine == 0 and num_sections == 0xFFFF and len(body) >= 56:
            # ANON_OBJECT_HEADER (bigobj / import)
            sig_ver, big_machine = struct.unpack_from("<HH", body, 4)
            if big_machine in (0xAA64, 0x8664, 0x014C):
                return big_machine
            continue
        if machine in (0xAA64, 0x8664, 0x014C):
            return machine
    return None


def capture_vcvars_env(vs_root: Path, target_arch: str) -> dict[str, str]:
    vcvarsall = vs_root / r"VC\Auxiliary\Build\vcvarsall.bat"
    if not vcvarsall.is_file():
        die(f"vcvarsall.bat not found at {vcvarsall}")
    host_machine = platform.machine().lower()
    host_tag = "arm64" if host_machine in ("arm64", "aarch64") else "amd64"
    vc_arg = host_tag if host_tag == target_arch else f"{host_tag}_{target_arch}"
    with tempfile.TemporaryDirectory() as tmp:
        bat = Path(tmp) / "vcvars_env.bat"
        bat.write_text(f'@echo off\r\ncall "{vcvarsall}" {vc_arg} >nul\r\nset\r\n', encoding="utf-8")
        out = subprocess.check_output(["cmd.exe", "/d", "/c", str(bat)], text=True, errors="replace")
    env: dict[str, str] = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            env[k] = v
    return env


def run_smoke_test(
    slice_name: str,
    vs_root: Path,
    clang_win: Path | None,
    vc_arch: str,
    skia_lib: Path,
    hb_lib: Path,
) -> None:
    print("== Link smoke test ==", flush=True)
    env = capture_vcvars_env(vs_root, vc_arch)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        smoke_c = tmp_dir / "smoke.c"
        smoke_exe = tmp_dir / "smoke.exe"
        smoke_c.write_text(SMOKE_SOURCE, encoding="utf-8")

        win_libs = [
            "dwrite.lib",
            "fontsub.lib",
            "ole32.lib",
            "oleaut32.lib",
            "uuid.lib",
            "user32.lib",
            "gdi32.lib",
            "usp10.lib",
            "advapi32.lib",
        ]
        includes = [
            f"-I{SKIA_DIR}",
            f"-I{ROOT_DIR / 'capi'}",
            f"-I{SKIA_DIR / 'third_party' / 'externals' / 'harfbuzz' / 'src'}",
        ]
        if clang_win and (clang_win / "bin" / "clang-cl.exe").is_file():
            target_flag = "--target=aarch64-pc-windows-msvc" if vc_arch == "arm64" else "--target=x86_64-pc-windows-msvc"
            cmd = [
                str(clang_win / "bin" / "clang-cl.exe"),
                target_flag,
                "/nologo",
                "/MD",
                "/DSK_C_API=",
                *includes,
                str(smoke_c),
                f"/Fe{smoke_exe}",
                "/link",
                str(skia_lib),
                str(hb_lib),
                *win_libs,
            ]
        else:
            cmd = [
                "cl.exe",
                "/nologo",
                "/MD",
                "/DSK_C_API=",
                *includes,
                str(smoke_c),
                f"/Fe{smoke_exe}",
                "/link",
                str(skia_lib),
                str(hb_lib),
                *win_libs,
            ]
        subprocess.run(cmd, cwd=str(tmp_dir), env=env, check=True)

        host_machine = platform.machine().lower()
        host_is_arm64 = host_machine in ("arm64", "aarch64")
        can_run = (slice_name == "windows-arm64" and host_is_arm64) or (
            slice_name == "windows-x64" and not host_is_arm64
        )
        if can_run:
            subprocess.run([str(smoke_exe)], cwd=str(tmp_dir), env=env, check=True)
            print("link and run smoke test passed", flush=True)
        else:
            print("link smoke test passed", flush=True)


def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in VALID_SLICES:
        die(f"usage: {sys.argv[0]} <{'|'.join(VALID_SLICES)}>")
    if os.name != "nt":
        die(f"{sys.argv[1]} must be built on Windows")

    slice_name = sys.argv[1]
    gn_cpu, vc_arch, expected_machine, expected_arch_name = VALID_SLICES[slice_name]

    gn_path, ninja_path = ensure_gn_and_ninja()
    vs_root = find_vs_installation(gn_cpu)
    win_vc = vs_root / "VC"
    win_sdk = find_win_sdk()
    clang_win = find_clang_win(vs_root)
    lib_cmd, lib_tool_name = find_librarian(clang_win, vs_root)

    print(f"== Toolchain: vs={vs_root}, sdk={win_sdk}, clang_win={clang_win}, lib={lib_tool_name} ==", flush=True)

    def gn_str(val: Path | str) -> str:
        # GN expects forward slashes or escaped backslashes; forward slashes work cleanly everywhere.
        return '"' + str(val).replace("\\", "/") + '"'

    extra_cflags = [
        "/MD",
        "-DSKIA_C_DLL",
        "-DSK_C_API=",
        "-DSK_AVOID_SLOW_RASTER_PIPELINE_BLURS",
        "-DSK_ENABLE_LEGACY_SHADERCONTEXT",
    ]
    cflags_literal = "extra_cflags=[" + ",".join(f'"{f}"' for f in extra_cflags) + "]"

    gn_args = [
        "is_official_build=true",
        "is_static_skiasharp=true",
        "skia_enable_tools=false",
        "skia_use_harfbuzz=false",
        "skia_use_icu=false",
        "skia_use_partition_alloc=false",
        "skia_use_dng_sdk=false",
        "skia_use_piex=false",
        "skia_use_system_expat=false",
        "skia_use_system_libjpeg_turbo=false",
        "skia_use_system_libpng=false",
        "skia_use_system_libwebp=false",
        "skia_use_system_zlib=false",
        "skia_enable_skottie=true",
        'target_os="win"',
        f'target_cpu="{gn_cpu}"',
        "skia_use_metal=false",
        "skia_enable_graphite=false",
        "skia_use_gl=false",
        "skia_use_egl=false",
        "skia_use_vulkan=false",
        "skia_use_dawn=false",
        "skia_use_angle=false",
        "skia_use_direct3d=false",
        # mono/skia's src/c/sk_document.cpp references SkXPS::MakeDocument unconditionally on Windows.
        "skia_use_xps=true",
        f"win_vc={gn_str(win_vc)}",
        f"win_sdk={gn_str(win_sdk)}",
        cflags_literal,
    ]
    if clang_win is not None:
        gn_args.append(f"clang_win={gn_str(clang_win)}")

    out_subdir = f"out/{slice_name}"
    out_dir = SKIA_DIR / out_subdir
    gn_args_str = " ".join(gn_args)

    print(f"== gn gen {out_subdir} ==", flush=True)
    print(gn_args_str, flush=True)
    subprocess.run(
        [
            str(gn_path),
            "gen",
            out_subdir,
            f"--script-executable={sys.executable}",
            f"--args={gn_args_str}",
        ],
        cwd=str(SKIA_DIR),
        check=True,
    )

    print("== ninja SkiaSharp HarfBuzzSharp ==", flush=True)
    subprocess.run(
        [str(ninja_path), "-C", out_subdir, "SkiaSharp", "HarfBuzzSharp"],
        cwd=str(SKIA_DIR),
        check=True,
    )

    compile_capi_wrappers(out_subdir, ninja_path, lib_cmd)

    merged_dir = out_dir / "merged"
    if merged_dir.exists():
        shutil.rmtree(merged_dir)
    merged_dir.mkdir(parents=True)

    skia_inputs = sorted(
        p for p in out_dir.glob("*.lib") if p.name.lower() != "harfbuzzsharp.lib"
    )
    if not skia_inputs:
        die(f"no .lib archives found in {out_dir}")

    skia_lib = merged_dir / "SkiaSharp.lib"
    hb_lib = merged_dir / "HarfBuzzSharp.lib"

    print(f"== Merging {len(skia_inputs)} archives into merged/SkiaSharp.lib ==", flush=True)
    subprocess.run(
        [*lib_cmd, f"/out:{skia_lib}", *(str(p) for p in skia_inputs)],
        check=True,
    )
    shutil.copy2(out_dir / "HarfBuzzSharp.lib", hb_lib)

    print("== Verifying symbols ==", flush=True)
    skia_syms = archive_symbols(skia_lib)
    missing_skia = [s for s in EXPECTED_SKIA_SYMBOLS if s not in skia_syms]
    if missing_skia:
        die(f"missing expected SkiaSharp C API symbols in {skia_lib}: {', '.join(missing_skia)}")

    hb_syms = archive_symbols(hb_lib)
    if "hb_shape" not in hb_syms:
        die(f"hb_shape not found in {hb_lib}")

    print("== Verifying COFF machine ==", flush=True)
    actual_machine = archive_coff_machine(skia_lib)
    if actual_machine != expected_machine:
        die(
            f"expected COFF machine 0x{expected_machine:04x} ({expected_arch_name}), "
            f"got {hex(actual_machine) if actual_machine is not None else 'none'}"
        )
    print(f"COFF machine confirmed: 0x{actual_machine:04x} ({expected_arch_name})", flush=True)

    run_smoke_test(slice_name, vs_root, clang_win, vc_arch, skia_lib, hb_lib)

    print("== Summary ==", flush=True)
    print(f"Slice:            {slice_name}")
    print(f"SkiaSharp.lib:    {skia_lib.stat().st_size / (1024 * 1024):.1f} MB ({expected_arch_name})")
    print(f"HarfBuzzSharp.lib: {hb_lib.stat().st_size / (1024 * 1024):.1f} MB ({expected_arch_name})")
    print(f"SkiaSharp C API symbol matches: {len(EXPECTED_SKIA_SYMBOLS)}")
    print(f"Output dir: {out_dir}")


if __name__ == "__main__":
    main()
