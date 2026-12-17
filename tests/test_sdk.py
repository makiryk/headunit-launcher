import hashlib
import importlib.util
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

# Ensure repo root is in sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import sdk


def archive_bytes(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return stream.getvalue()


def metadata_package(path, channel='channel-0', host='windows', arch='x64'):
    return f'''<remotePackage path="{path}">
      <revision><major>36</major><minor>1</minor><micro>2</micro></revision>
      <channelRef ref="{channel}"/><uses-license ref="android-license"/>
      <archives><archive><host-os>{host}</host-os><host-arch>{arch}</host-arch>
      <complete><url>tools.zip</url><size>123</size><checksum>abc123</checksum>
      </complete></archive></archives></remotePackage>'''


class SdkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_path_mappings_and_candidates(self):
        with patch.dict(os.environ, {'LOCALAPPDATA': str(self.root),
                                    'ANDROID_HOME': 'home-sdk',
                                    'ANDROID_SDK_ROOT': 'root-sdk'}, clear=True):
            default = self.root / 'Android' / 'Sdk'
            self.assertEqual(sdk.default_install_dir(), default)
            self.assertEqual(sdk.sdk_candidates('custom'),
                             [Path('custom'), Path('home-sdk'), Path('root-sdk'), default])
        with patch.dict(os.environ, {}, clear=True), patch('sdk.Path.home', return_value=self.root):
            default = self.root / 'AppData' / 'Local' / 'Android' / 'Sdk'
            self.assertEqual(sdk.default_install_dir(), default)
            self.assertEqual(sdk.sdk_candidates(), [default])
        self.assertEqual(sdk.adb_in(self.root), self.root / 'platform-tools' / 'adb.exe')
        self.assertEqual(sdk.dhu_dir_in(self.root), self.root / 'extras' / 'google' / 'auto')
        self.assertEqual(sdk.dhu_in(self.root), sdk.dhu_dir_in(self.root) / 'desktop-head-unit.exe')

    def test_read_revision(self):
        props = self.root / 'source.properties'
        self.assertIsNone(sdk.read_revision(self.root))
        for content, expected in [('Pkg.Desc=tools\nPkg.Revision= 36.0.1 \n', '36.0.1'),
                                  ('Pkg.Revision=\n', ''), ('invalid\n', None)]:
            props.write_text(content, encoding='utf-8')
            self.assertEqual(sdk.read_revision(self.root), expected)
        with patch.object(Path, 'read_text', side_effect=PermissionError):
            self.assertIsNone(sdk.read_revision(self.root))

    def test_detect_first_candidate_with_tools_wins(self):
        roots = [self.root / name for name in ('empty', 'first', 'second')]
        for root in roots[1:]:
            adb = sdk.adb_in(root)
            adb.parent.mkdir(parents=True)
            adb.touch()
        with patch('sdk.sdk_candidates', return_value=roots) as candidates, \
                patch('sdk.read_revision', return_value='1.2') as revision:
            status = sdk.detect('custom')
        candidates.assert_called_once_with('custom')
        self.assertEqual(status, sdk.SdkStatus(roots[1], sdk.adb_in(roots[1]), None, '1.2', None))
        revision.assert_called_once_with(sdk.adb_in(roots[1]).parent)

    def test_detect_dhu_uses_path_adb(self):
        dhu = sdk.dhu_in(self.root)
        dhu.parent.mkdir(parents=True)
        dhu.touch()
        with patch('sdk.sdk_candidates', return_value=[self.root]), \
                patch('sdk.shutil.which', return_value='path/adb'), \
                patch('sdk.read_revision', return_value='2'):
            self.assertEqual(sdk.detect(), sdk.SdkStatus(self.root, Path('path/adb'), dhu, None, '2'))

    def test_detect_no_tools(self):
        for custom in (None, 'custom'):
            with self.subTest(custom=custom), patch('sdk.sdk_candidates', return_value=[]), \
                    patch('sdk.default_install_dir', return_value=self.root), \
                    patch('sdk.shutil.which', return_value=None):
                expected = Path(custom) if custom else self.root
                self.assertEqual(sdk.detect(custom), sdk.SdkStatus(expected, None, None, None, None))

    def test_safe_extract_normal_zip(self):
        archive = self.root / 'normal.zip'
        archive.write_bytes(archive_bytes({'nested/file.txt': 'hello'}))
        out = self.root / 'out'
        sdk._safe_extract(archive, out)
        self.assertEqual((out / 'nested/file.txt').read_text(), 'hello')

    def test_safe_extract_rejects_traversal_and_absolute_paths(self):
        for name in ('../escape.txt', 'nested/../../escape.txt',
                     str(self.root / 'absolute.txt'), '..\\escape.txt'):
            with self.subTest(name=name):
                archive = self.root / 'bad.zip'
                archive.write_bytes(archive_bytes({'safe.txt': 'safe', name: 'bad'}))
                out = self.root / 'out'
                with self.assertRaises(RuntimeError):
                    sdk._safe_extract(archive, out)
                self.assertFalse(out.exists())

    def test_fetch_remote_metadata_and_filters(self):
        xml = ('<repository xmlns="urn:android"><license id="android-license"> Terms </license>'
               + metadata_package(sdk.PKG_PLATFORM_TOOLS)
               + metadata_package(sdk.PKG_DHU)
               + metadata_package('ignored')
               + metadata_package(sdk.PKG_PLATFORM_TOOLS, channel='channel-1')
               + metadata_package(sdk.PKG_PLATFORM_TOOLS, host='linux')
               + metadata_package(sdk.PKG_PLATFORM_TOOLS, arch='x86') + '</repository>')
        with patch('sdk.urllib.request.urlopen', return_value=io.BytesIO(xml.encode())) as open_url:
            packages, licenses = sdk.fetch_remote(timeout=12)
        open_url.assert_called_once_with(sdk.REPO_XML, timeout=12)
        self.assertEqual(licenses, {'android-license': 'Terms'})
        self.assertEqual(set(packages), {sdk.PKG_PLATFORM_TOOLS, sdk.PKG_DHU})
        for path, package in packages.items():
            self.assertEqual(package, sdk.RemotePackage(path, '36.1.2', sdk.REPO_BASE + 'tools.zip',
                                                        123, 'abc123', 'android-license'))

    def test_fetch_remote_rejects_entities(self):
        xml = b'<!DOCTYPE repository [<!ENTITY x "expanded">]><repository>&x;</repository>'
        with patch('sdk.urllib.request.urlopen', return_value=io.BytesIO(xml)):
            with self.assertRaises(ValueError if sdk.ET.__name__.startswith('xml.') else sdk.ET.EntitiesForbidden):
                sdk.fetch_remote()

    def test_stdlib_fallback_rejects_dtd(self):
        spec = importlib.util.spec_from_file_location('sdk_fallback', sdk.__file__)
        module = importlib.util.module_from_spec(spec)
        with patch.dict('sys.modules', {'defusedxml': None, 'sdk_fallback': module}):
            spec.loader.exec_module(module)
        self.assertEqual(module._parse_metadata(b'<repository/>').tag, 'repository')
        for xml in (b'<!DOCTYPE repository [<!ENTITY x "expanded">]><repository>&x;</repository>',
                    '<!DOCTYPE repository SYSTEM "file:///secret"><repository/>'.encode('utf-16')):
            with self.assertRaises(ValueError):
                module._parse_metadata(xml)

    def test_non_https_urls_rejected_before_network(self):
        for url in ('http://example.com/pkg.zip', 'file:///tmp/pkg.zip', 'ftp://example.com/pkg.zip'):
            with self.subTest(url=url), patch('sdk.urllib.request.urlopen') as open_url:
                with patch('sdk.REPO_XML', url), self.assertRaises(ValueError):
                    sdk.fetch_remote()
                package = sdk.RemotePackage(sdk.PKG_PLATFORM_TOOLS, '1', url, 0, '', '')
                with self.assertRaises(ValueError):
                    sdk.install(package, self.root / 'sdk', Mock())
                open_url.assert_not_called()

    def test_install_download_checksum_and_extract(self):
        for path, entry, destination in (
                (sdk.PKG_PLATFORM_TOOLS, 'platform-tools/adb.exe', 'platform-tools'),
                (sdk.PKG_DHU, 'desktop-head-unit.exe', 'extras/google/auto')):
            with self.subTest(path=path):
                data = archive_bytes({entry: 'binary'})
                package = sdk.RemotePackage(path, '1', 'https://example.com/pkg.zip', len(data),
                                            hashlib.sha1(data, usedforsecurity=False).hexdigest(), '')
                progress = Mock()
                with patch('sdk.urllib.request.urlopen', return_value=io.BytesIO(data)) as open_url:
                    dest = sdk.install(package, self.root, progress)
                self.assertEqual(dest, self.root / destination)
                self.assertEqual((dest / Path(entry).name).read_text(), 'binary')
                progress.assert_called_once_with(path, len(data), len(data))
                open_url.assert_called_once_with(package.url, timeout=60)
                self.assertEqual(list(self.root.glob('.aa-dl-*')), [])

    def test_install_checksum_mismatch_preserves_existing_files(self):
        existing = sdk.adb_in(self.root)
        existing.parent.mkdir(parents=True)
        existing.write_text('original')
        data = archive_bytes({'platform-tools/adb.exe': 'replacement'})
        package = sdk.RemotePackage(sdk.PKG_PLATFORM_TOOLS, '1', 'https://example.com/pkg.zip',
                                    len(data), 'invalid-checksum', '')
        with patch('sdk.urllib.request.urlopen', return_value=io.BytesIO(data)), \
                patch('sdk._safe_extract') as extract:
            with self.assertRaises(RuntimeError):
                sdk.install(package, self.root, Mock())
        extract.assert_not_called()
        self.assertEqual(existing.read_text(), 'original')
        self.assertEqual(list(self.root.glob('.aa-dl-*')), [])

    def test_install_without_checksum_is_refused_before_network(self):
        package = sdk.RemotePackage(sdk.PKG_PLATFORM_TOOLS, '1', 'https://example.com/pkg.zip', 1, '', '')
        with patch('sdk.urllib.request.urlopen') as open_url, self.assertRaises(RuntimeError):
            sdk.install(package, self.root, Mock())
        open_url.assert_not_called()

    def _install_new_adb(self):
        data = archive_bytes({'platform-tools/adb.exe': 'new'})
        package = sdk.RemotePackage(sdk.PKG_PLATFORM_TOOLS, '2', 'https://example.com/pkg.zip', len(data),
                                    hashlib.sha1(data, usedforsecurity=False).hexdigest(), '')
        with patch('sdk.urllib.request.urlopen', return_value=io.BytesIO(data)):
            sdk.install(package, self.root, Mock())

    def _old_platform_tools(self):
        tools = self.root / 'platform-tools'
        tools.mkdir()
        for name in ('adb.exe', 'fastboot.exe'):
            (tools / name).write_text('old')
        return tools

    def test_update_replaces_whole_directory(self):
        tools = self._old_platform_tools()
        self._install_new_adb()
        self.assertEqual([p.name for p in tools.iterdir()], ['adb.exe'])
        self.assertEqual((tools / 'adb.exe').read_text(), 'new')
        self.assertEqual([p.name for p in self.root.iterdir()], ['platform-tools'])

    @unittest.skipUnless(os.name == 'nt', 'Windows のファイルロックを使う')
    def test_update_while_file_in_use_keeps_old_files(self):
        tools = self._old_platform_tools()
        with open(tools / 'fastboot.exe', 'rb'), self.assertRaises(RuntimeError):
            self._install_new_adb()
        self.assertEqual({p.name: p.read_text() for p in tools.iterdir()},
                         {'adb.exe': 'old', 'fastboot.exe': 'old'})

    def test_failed_swap_restores_old_files(self):
        tools = self._old_platform_tools()
        rename = Path.rename

        def fail_for_new(path, target):
            if path.parent.name == 'x':
                raise PermissionError('simulated')
            return rename(path, target)
        with patch.object(Path, 'rename', fail_for_new), self.assertRaises(PermissionError):
            self._install_new_adb()
        self.assertEqual((tools / 'adb.exe').read_text(), 'old')

    def test_packages_to_install(self):
        adb, dhu = sdk.adb_in(self.root), sdk.dhu_in(self.root)
        tools = sdk.RemotePackage(sdk.PKG_PLATFORM_TOOLS, '37.0.3', '', 0, '', '')
        unit = sdk.RemotePackage(sdk.PKG_DHU, '2.0', '', 0, '', '')
        remote = {tools.path: tools, unit.path: unit}
        for status, expected in (
                (sdk.SdkStatus(self.root, None, None, None, None), [tools, unit]),
                (sdk.SdkStatus(self.root, adb, None, '30.0.0', None), [unit]),
                (sdk.SdkStatus(self.root, None, dhu, None, '1.0'), [tools]),
                (sdk.SdkStatus(self.root, adb, dhu, '37.0.3', '2.0.0'), []),
                (sdk.SdkStatus(self.root, adb, dhu, '30.0.0', '2.0'), [tools]),
                (sdk.SdkStatus(self.root, Path('path/adb'), dhu, None, '2.0'), [])):
            with self.subTest(status=status):
                self.assertEqual(sdk.packages_to_install(status, remote), expected)


if __name__ == '__main__':
    unittest.main()
