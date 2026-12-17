"""Android SDK（platform-tools と Desktop Head Unit）の検出とインストール。

Android Studio が無くても、Google の SDK リポジトリから必要な 2 パッケージだけを
取得して、Android Studio と同じ標準の場所（%LOCALAPPDATA%\\Android\\Sdk）に展開する。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

try:
    import defusedxml.ElementTree as ET
except ImportError:
    # The fallback parser below rejects all DTD declarations.
    import xml.etree.ElementTree as ET  # nosec B405

    class _NoDTDTreeBuilder(ET.TreeBuilder):
        def doctype(self, name, pubid, system):
            raise ValueError("DTD declarations are forbidden in SDK metadata")

    def _parse_metadata(data: bytes):
        # Reject DTDs before any entity declarations can be used.
        parser = ET.XMLParser(target=_NoDTDTreeBuilder())  # nosec B314
        return ET.fromstring(data, parser=parser)  # nosec B314
else:
    _parse_metadata = ET.fromstring

REPO_BASE = "https://dl.google.com/android/repository/"
REPO_XML = REPO_BASE + "repository2-3.xml"
PKG_PLATFORM_TOOLS = "platform-tools"
PKG_DHU = "extras;google;auto"
GEARHEAD_PKG = "com.google.android.projection.gearhead"


def default_install_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "Android" / "Sdk"


def sdk_candidates(custom: str | None = None) -> list[Path]:
    paths: list[Path] = []
    if custom:
        paths.append(Path(custom))
    for key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(key):
            paths.append(Path(os.environ[key]))
    paths.append(default_install_dir())
    return paths


def adb_in(sdk: Path) -> Path:
    return sdk / "platform-tools" / "adb.exe"


def dhu_dir_in(sdk: Path) -> Path:
    return sdk / "extras" / "google" / "auto"


def dhu_in(sdk: Path) -> Path:
    return dhu_dir_in(sdk) / "desktop-head-unit.exe"


def read_revision(pkg_dir: Path) -> str | None:
    props = pkg_dir / "source.properties"
    try:
        for line in props.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("Pkg.Revision="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return None


@dataclass
class SdkStatus:
    root: Path
    adb: Path | None
    dhu: Path | None
    adb_rev: str | None
    dhu_rev: str | None


def detect(custom: str | None = None) -> SdkStatus:
    """候補の中で最初に何か見つかった SDK を返す。何も無ければ既定のインストール先。"""
    for root in sdk_candidates(custom):
        adb, dhu = adb_in(root), dhu_in(root)
        if adb.exists() or dhu.exists():
            return SdkStatus(
                root=root,
                adb=adb if adb.exists() else _adb_on_path(),
                dhu=dhu if dhu.exists() else None,
                adb_rev=read_revision(adb.parent) if adb.exists() else None,
                dhu_rev=read_revision(dhu.parent) if dhu.exists() else None,
            )
    root = Path(custom) if custom else default_install_dir()
    return SdkStatus(root=root, adb=_adb_on_path(), dhu=None, adb_rev=None, dhu_rev=None)


def _adb_on_path() -> Path | None:
    found = shutil.which("adb")
    return Path(found) if found else None


# ---- リモートリポジトリ ----------------------------------------------------

@dataclass
class RemotePackage:
    path: str
    revision: str
    url: str
    size: int
    sha1: str
    license_id: str


def _name(el: ET.Element) -> str:
    return el.tag.rsplit("}", 1)[-1]


def _child(el: ET.Element, name: str) -> ET.Element | None:
    for c in el:
        if _name(c) == name:
            return c
    return None


def _text(el: ET.Element | None, name: str, default: str = "") -> str:
    c = _child(el, name) if el is not None else None
    return (c.text or "").strip() if c is not None and c.text else default


def _require_https(url: str) -> str:
    if not url.startswith("https://"):
        raise ValueError("SDK downloads require an https:// URL")
    return url


def fetch_remote(timeout: float = 30) -> tuple[dict[str, RemotePackage], dict[str, str]]:
    """安定版チャンネル（channel-0）の Windows 用パッケージ情報とライセンス文を返す。"""
    url = _require_https(REPO_XML)
    # Only HTTPS URLs pass the validation above.
    with urllib.request.urlopen(url, timeout=timeout) as r:  # nosec B310
        root = _parse_metadata(r.read())

    licenses = {el.get("id", ""): (el.text or "").strip() for el in root if _name(el) == "license"}
    packages: dict[str, RemotePackage] = {}
    for pkg in root:
        if _name(pkg) != "remotePackage" or pkg.get("path") not in (PKG_PLATFORM_TOOLS, PKG_DHU):
            continue
        channel = _child(pkg, "channelRef")
        if channel is None or channel.get("ref") != "channel-0":
            continue
        rev_el = _child(pkg, "revision")
        rev = ".".join(p for p in (_text(rev_el, "major"), _text(rev_el, "minor"), _text(rev_el, "micro")) if p)
        lic = _child(pkg, "uses-license")
        archives = _child(pkg, "archives")
        for arc in list(archives) if archives is not None else []:
            if _text(arc, "host-os") != "windows" or _text(arc, "host-arch", "x64") != "x64":
                continue
            complete = _child(arc, "complete")
            checksum = _child(complete, "checksum") if complete is not None else None
            packages[pkg.get("path", "")] = RemotePackage(
                path=pkg.get("path", ""),
                revision=rev,
                url=REPO_BASE + _text(complete, "url"),
                size=int(_text(complete, "size", "0")),
                sha1=(checksum.text or "").strip() if checksum is not None else "",
                license_id=lic.get("ref", "") if lic is not None else "",
            )
    return packages, licenses


def _rev_key(rev: str | None) -> tuple[str, ...]:
    """「2.0」と「2.0.0」を同じ版とみなすための比較用の値。"""
    parts = (rev or "").split(".")
    while len(parts) > 1 and parts[-1] == "0":
        parts.pop()
    return tuple(parts)


def packages_to_install(status: SdkStatus, packages: dict[str, RemotePackage]) -> list[RemotePackage]:
    """入れる必要のあるパッケージだけを返す。

    足りないものがあれば、足りないものだけ。両方そろっていれば、版が違うものだけ（更新）。
    PATH で見つかった adb はこの SDK のものではないので、更新の対象にしない。
    """
    missing = [path for path, found in ((PKG_PLATFORM_TOOLS, status.adb), (PKG_DHU, status.dhu)) if not found]
    if missing:
        return [packages[path] for path in missing]
    installed = {PKG_DHU: status.dhu_rev}
    if status.adb == adb_in(status.root):
        installed[PKG_PLATFORM_TOOLS] = status.adb_rev
    return [packages[path] for path, rev in installed.items() if _rev_key(rev) != _rev_key(packages[path].revision)]


def _replace_dir(src: Path, dest: Path) -> None:
    """dest を src に置き換える。失敗したら元の dest に戻す。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        src.rename(dest)
        return
    old = dest.with_name(f".{dest.name}.old-{time.time_ns()}")
    try:
        dest.rename(old)  # 使用中のファイルがあると、何も変えずにここで失敗する
    except OSError as e:
        raise RuntimeError(f"{dest} が使用中のため更新できません。adb や Android Studio を終了してやり直してください") from e
    try:
        src.rename(dest)
    except OSError:
        old.rename(dest)
        raise
    shutil.rmtree(old, ignore_errors=True)


def install(pkg: RemotePackage, sdk_root: Path, progress: Callable[[str, int, int], None]) -> Path:
    """パッケージをダウンロード・検証して SDK 内の決まった場所へ展開する。展開先を返す。"""
    url = _require_https(pkg.url)
    if not pkg.sha1:
        raise RuntimeError(f"{pkg.path}: チェックサムの情報がないため、インストールを中止しました")
    sdk_root.mkdir(parents=True, exist_ok=True)
    if pkg.path == PKG_PLATFORM_TOOLS:
        dest, inner = sdk_root / "platform-tools", "platform-tools"
    elif pkg.path == PKG_DHU:
        dest, inner = dhu_dir_in(sdk_root), ""
    else:
        raise ValueError(pkg.path)

    with tempfile.TemporaryDirectory(dir=sdk_root, prefix=".aa-dl-", ignore_cleanup_errors=True) as tmp:
        zip_path = Path(tmp) / "pkg.zip"
        # Google upstream XML uses SHA-1 for metadata checksums, not signatures.
        sha1 = hashlib.sha1(usedforsecurity=False)
        done = 0
        # Only HTTPS URLs pass the validation at function entry.
        with urllib.request.urlopen(url, timeout=60) as r, open(zip_path, "wb") as f:  # nosec B310
            while chunk := r.read(256 * 1024):
                f.write(chunk)
                sha1.update(chunk)
                done += len(chunk)
                progress(pkg.path, done, pkg.size)
        if sha1.hexdigest() != pkg.sha1:
            raise RuntimeError(f"{pkg.path}: チェックサムが一致しません（ダウンロードが壊れています）")

        staging = Path(tmp) / "x"
        _safe_extract(zip_path, staging)
        src = staging / inner if inner else staging
        if not src.is_dir():
            raise RuntimeError(f"{pkg.path}: 想定外のアーカイブ構成です")

        _replace_dir(src, dest)
    return dest


def _safe_extract(zip_path: Path, out: Path) -> None:
    out = out.resolve()
    with zipfile.ZipFile(zip_path) as z:
        for member in z.infolist():
            target = (out / member.filename).resolve()
            if out != target and out not in target.parents:
                raise RuntimeError(f"不正なパスを含むアーカイブです: {member.filename}")
        z.extractall(out)
