import fnmatch
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import struct
import subprocess
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('build_support', ROOT / 'scripts/build-support.py')
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)


class BuildTests(unittest.TestCase):
    def test_inputs(self):
        for value in ('999.0.0.1', '$(printf injected)', '127.0.0.1', '192.168.1.0', '224.0.0.1'):
            with self.subTest(value=value), patch.dict(os.environ, {'LAN_IP': value}):
                with self.assertRaises(ValueError): build.configuration()
        for value in ('0', '4096;true', '-1', '999999999999999999999'):
            with self.subTest(value=value), patch.dict(os.environ, {'ROOTFS_PARTSIZE': value}):
                with self.assertRaises(ValueError): build.configuration()

    def test_recipes(self):
        added, removed = build.recipe('packages-add.txt'), build.recipe('packages-remove.txt')
        self.assertFalse(set(added) & set(removed))
        for name in ('quickstart', 'luci-app-quickstart', 'luci-app-diskman', 'parted', 'kmod-bluetooth'):
            self.assertIn(name, removed)
        self.assertFalse(set(build.DRIVERS + build.DOCKER + ['rpcbind', 'libsensors5', 'libdrm']) & set(removed))

    def test_mwan3_recipe_entries_have_pinned_workflow_hashes(self):
        workflow = (ROOT / '.github/workflows/build.yml').read_text()
        self.assertIn('OWRT_RELEASE:', workflow)
        pinned = re.findall(r'^\s*\S+/(\S+\.apk)\s+([0-9a-f]{64})\s*$', workflow, re.M)
        for name in ('mwan3', 'luci-app-mwan3', 'luci-i18n-mwan3-zh-cn', 'iptables-mod-ipopt'):
            if name != 'iptables-mod-ipopt':
                self.assertIn(name, build.recipe('packages-add.txt'))
            matches = [h for f, h in pinned if f.startswith(name + '-')]
            self.assertEqual(len(matches), 1, f'{name} must have exactly one pinned apk')
        self.assertEqual(dict(pinned), {
            'mwan3-2.12.0-r3.apk': '053b489ffe34d16825780cb85f5cbd8106d90d7163f3ff6427972c476828156d',
            'luci-app-mwan3-26.345.78775~a82301f.apk': '5e56451a76fac25e40cdfa47d936f4cddbd9b32d66b6ca6a762cf8a301486560',
            'luci-i18n-mwan3-zh-cn-26.345.78775~a82301f.apk': 'f61ede9ff5b4b5f0006abbdea82709925070e13d9ddc0c547541da8d1fc9eb6a',
            'iptables-mod-ipopt-1.8.10-r3.apk': '7cb4db970178d07f017c8fcf71159f18d7c196080c2460d58f07ccaef5fe2362',
        })

    def test_openbox_recipe_is_pinned_and_injected(self):
        workflow = (ROOT / '.github/workflows/build.yml').read_text()
        self.assertIn('OPENBOX_VERSION: v0.1.519', workflow)
        self.assertIn('d5efdb06cabcb6fad42f52727655b378033a094057b742d2decb36677689f0b3', workflow)
        self.assertIn('INCLUDE_OPENBOX', workflow)
        script = self.workflow_run_script('- name: Install verified Open-Box package')
        self.assertIn('open-box-${OPENBOX_VERSION}-openwrt-arm64.apk', script)
        self.assertIn('sha256sum -c -', script)
        self.assertIn('tar -xzf "$APK"', script)
        self.assertIn('cp -a "$WORK/." "$RUNNER_TEMP/files-overlay/"', script)
        self.assertNotIn('$IB_DIR/packages/', script)

    def test_option_matrix(self):
        for gui in ('true', 'false'):
            for docker in ('true', 'false'):
                for samwaf in ('true', 'false'):
                    for openbox in ('true', 'false'):
                        with self.subTest(gui=gui, docker=docker, samwaf=samwaf, openbox=openbox), tempfile.TemporaryDirectory() as td:
                            env = {'RUNNER_TEMP': td, 'GITHUB_ENV': td + '/env', 'WITH_GUI_EXTRAS': gui,
                                   'INCLUDE_DOCKER': docker, 'INCLUDE_SAMWAF': samwaf, 'INCLUDE_OPENBOX': openbox}
                            with patch.dict(os.environ, env): build.configure()
                            config = json.loads((Path(td) / 'build-config.json').read_text())
                            self.assertEqual('docker' in config['required'], docker == 'true')
                            self.assertEqual('docker' in config['removed'], docker == 'false')
                            self.assertEqual('luci-app-store' in config['required'], gui == 'true')
                            self.assertEqual((Path(td) / 'files-overlay/etc/init.d/samwaf').exists(), samwaf == 'true')
                            self.assertNotIn('open-box', config['required'])
                            self.assertNotIn('open-box', config['removed'])
                            self.assertEqual((Path(td) / 'files-overlay/etc/uci-defaults/99-openbox').exists(), openbox == 'true')
                            script = (Path(td) / 'files-overlay/etc/uci-defaults/99-lan-ip').read_text()
                            self.assertIn('/etc/uci-defaults/.upgrading', script)
                            self.assertNotIn('/upper/etc/config/network', script)

    def test_lan_defaults_only_apply_on_clean_boot(self):
        with tempfile.TemporaryDirectory() as td:
            temp = Path(td)
            with patch.dict(os.environ, {'RUNNER_TEMP': td, 'GITHUB_ENV': td + '/env'}): build.configure()
            script = (temp / 'files-overlay/etc/uci-defaults/99-lan-ip').read_text().replace('/etc/uci-defaults/.upgrading', td + '/upgrading')
            stub = 'uci() { printf "%s\\n" "$*"; };\n'
            result = subprocess.run(['sh', '-s'], input=stub + script, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0)
            self.assertIn('network.lan.ipaddr=192.168.199.1', result.stdout)
            (temp / 'upgrading').touch()
            result = subprocess.run(['sh', '-s'], input=stub + script, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, '')

    def test_openbox_default_panel_port_is_created_only_when_missing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / 'opt/open-box'
            data = root / 'data'
            data.mkdir(parents=True)
            script = (ROOT / 'files/etc/uci-defaults/99-openbox').read_text().replace('/opt/open-box', str(root))
            subprocess.run(['sh', '-s'], input=script, text=True, check=True)
            self.assertEqual((data / 'panel-port').read_text(), '3036\n')
            (data / 'panel-port').write_text('4567\n')
            subprocess.run(['sh', '-s'], input=script, text=True, check=True)
            self.assertEqual((data / 'panel-port').read_text(), '4567\n')
            (data / 'panel-port').unlink()
            (data / 'openbox.sqlite').write_text('existing')
            subprocess.run(['sh', '-s'], input=script, text=True, check=True)
            self.assertEqual((data / 'panel-port').read_text(), '2026\n')

    def test_missing_image_fails(self):
        with tempfile.TemporaryDirectory() as td:
            temp = Path(td)
            (temp / 'build-config.json').write_text('{}')
            with patch.dict(os.environ, {'RUNNER_TEMP': td, 'IB_DIR': td, 'PROFILE': 'test'}):
                with self.assertRaisesRegex(ValueError, 'artifact'): build.collect()

    def test_gzip_accepts_sysupgrade_trailer_but_rejects_corruption(self):
        with tempfile.TemporaryDirectory() as td:
            image = Path(td) / 'image.img.gz'
            with gzip.open(image, 'wb') as stream: stream.write(b'firmware')
            build.verify_gzip(image)
            with image.open('ab') as stream: stream.write(b'sysupgrade-metadata-trailer')
            build.verify_gzip(image)
            image.write_bytes(b'not gzip at all')
            with self.assertRaisesRegex(ValueError, 'gzip integrity'): build.verify_gzip(image)

    def test_exact_artifacts_and_checksums(self):
        with tempfile.TemporaryDirectory() as td:
            temp = Path(td)
            target = temp / 'bin/targets/rockchip/armv8'; target.mkdir(parents=True)
            (temp / 'build_dir/target-test/root-rockchip').mkdir(parents=True)
            for name in ('usr/libexec/fan-control', 'etc/init.d/fan-control', 'etc/uci-defaults/99-fan-control'):
                script = temp / 'build_dir/target-test/root-rockchip' / name
                script.parent.mkdir(parents=True, exist_ok=True)
                script.write_text('#!/bin/sh\n')
                script.chmod(0o755)
            stem = 'istoreos-rockchip-armv8-test'
            with gzip.open(target / (stem + '-squashfs-sysupgrade.img.gz'), 'wb') as stream: stream.write(b'firmware')
            (target / (stem + '.manifest')).write_text('base - 1\n')
            (temp / 'build-config.json').write_text(json.dumps({'required': ['base'], 'removed': ['forbidden'], 'options': {'INCLUDE_SAMWAF': False}}))
            (temp / 'source-checksums.txt').write_text('source fixture\n')
            env = {'RUNNER_TEMP': td, 'IB_DIR': td, 'PROFILE': 'test', 'IB_SHA': 'a' * 64, 'GITHUB_SHA': 'b' * 40}
            with patch.object(build, 'ROOT', temp), patch.dict(os.environ, env): build.collect()
            files = {p.name for p in (temp / 'out').iterdir()}
            listed = {line.split('  ')[1] for line in (temp / 'out/SHA256SUMS.txt').read_text().splitlines()}
            self.assertEqual(files - {'SHA256SUMS.txt'}, listed)
            subprocess.run(['sha256sum', '-c', 'SHA256SUMS.txt'], cwd=temp / 'out', check=True, capture_output=True)

    def test_collect_requires_openbox_runtime_when_enabled(self):
        with tempfile.TemporaryDirectory() as td:
            temp = Path(td)
            target = temp / 'bin/targets/rockchip/armv8'; target.mkdir(parents=True)
            root = temp / 'build_dir/target-test/root-rockchip'
            root.mkdir(parents=True)
            for name in ('usr/libexec/fan-control', 'etc/init.d/fan-control', 'etc/uci-defaults/99-fan-control'):
                script = root / name
                script.parent.mkdir(parents=True, exist_ok=True)
                script.write_text('#!/bin/sh\n')
                script.chmod(0o755)
            stem = 'istoreos-rockchip-armv8-test'
            with gzip.open(target / (stem + '-squashfs-sysupgrade.img.gz'), 'wb') as stream: stream.write(b'firmware')
            (target / (stem + '.manifest')).write_text('base - 1\n')
            (temp / 'build-config.json').write_text(json.dumps({
                'required': ['base'], 'removed': [],
                'options': {'INCLUDE_SAMWAF': False, 'INCLUDE_OPENBOX': True}}))
            (temp / 'source-checksums.txt').write_text('source fixture\n')
            env = {'RUNNER_TEMP': td, 'IB_DIR': td, 'PROFILE': 'test', 'IB_SHA': 'a' * 64, 'GITHUB_SHA': 'b' * 40}
            with patch.object(build, 'ROOT', temp), patch.dict(os.environ, env):
                with self.assertRaisesRegex(ValueError, 'opt/open-box/bin/openbox-panel'): build.collect()
                for name in ('opt/open-box/bin/openbox-panel', 'opt/open-box/bin/sing-box', 'opt/open-box/bin/mihomo',
                             'etc/init.d/openbox', 'etc/init.d/openbox-panel', 'etc/uci-defaults/99-openbox'):
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text('#!/bin/sh\n')
                    path.chmod(0o755)
                for name in ('usr/share/luci/menu.d/luci-app-openbox.json', 'usr/share/rpcd/acl.d/luci-app-openbox.json',
                             'www/luci-static/resources/view/openbox/main.js'):
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text('{}\n')
                (root / 'etc/rc.d').mkdir(parents=True, exist_ok=True)
                (root / 'etc/rc.d/S98openbox-panel').write_text('#!/bin/sh\n')
                build.collect()
            self.assertTrue((temp / 'out' / 'SHA256SUMS.txt').is_file())

    def test_archive_extraction_does_not_traverse(self):
        with tempfile.TemporaryDirectory() as td:
            temp = Path(td)
            with tarfile.open(temp / 'test.tar.gz', 'w:gz') as archive:
                member = tarfile.TarInfo('../../SamWafLinux_arm64'); member.size = 6
                archive.addfile(member, io.BytesIO(b'binary'))
            subprocess.run(['python3', str(ROOT / 'scripts/extract-samwaf.py'), str(temp / 'test.tar.gz'), str(temp / 'output')], check=True)
            self.assertEqual((temp / 'output').read_bytes(), b'binary')

    def test_acl(self):
        acl = json.loads((ROOT / 'files/usr/share/rpcd/acl.d/luci-app-samwaf.json').read_text())['luci-app-samwaf']
        readonly = acl['read']['file']
        for command in ('start', 'stop', 'restart', 'set_port 1234', 'upgrade v1.3.24', '_upgrade v1.3.24'):
            self.assertFalse(any(fnmatch.fnmatch('/usr/libexec/samwafctl ' + command, pattern) for pattern in readonly))
        self.assertFalse(any(fnmatch.fnmatch('/usr/libexec/samwafctl _upgrade v1.3.24', pattern) for pattern in acl['write']['file']))

    def workflow_run_script(self, step):
        workflow = (ROOT / '.github/workflows/build.yml').read_text()
        section = workflow.split('      ' + step + '\n', 1)[1]
        block = section.split('        run: |\n', 1)[1]
        lines = []
        for line in block.splitlines():
            if line and not line.startswith('          '): break
            lines.append(line[10:])
        return '\n'.join(lines) + '\n'

    def test_build_failure_annotations_preserve_make_status(self):
        script = self.workflow_run_script('- name: Build image')
        cases = (
            ('secondary', 'ordinary output\nERROR: missing fixture package\n', 'ERROR: missing fixture package', 23),
            ('no matches', 'ordinary output\nlast diagnostic line\n', 'last diagnostic line', 23),
            ('filtered matches', 'ERROR: failed to read repositories\n', 'failed to read repositories', 23),
            ('head SIGPIPE', ''.join(f'unable to select packages: fixture {i}\n' for i in range(20000)), 'fixture 0', 23),
            ('large secondary', ''.join(f'ERROR: fixture {i}\n' for i in range(20000)), 'fixture 19999', 23),
            ('empty log', '', 'make image failed', 23),
            ('success', 'build completed\n', '', 0),
        )
        for name, log, expected, rc in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as td:
                temp = Path(td)
                mocks = temp / 'mocks'; mocks.mkdir()
                source = temp / 'make-output'; source.write_text(log)
                make = mocks / 'make'
                make.write_text('#!/usr/bin/env python3\nimport os, sys\nfrom pathlib import Path\nsys.stdout.write(Path(os.environ["TEST_MAKE_LOG"]).read_text())\nsys.exit(int(os.environ["TEST_MAKE_RC"]))\n')
                make.chmod(0o755)
                env = {**os.environ, 'PATH': str(mocks) + ':' + os.environ['PATH'],
                       'GITHUB_WORKSPACE': td, 'RUNNER_TEMP': td, 'IB_DIR': td,
                       'PROFILE': 'test', 'PACKAGES': 'base', 'ROOTFS_PARTSIZE': '4096',
                       'TEST_MAKE_LOG': str(source), 'TEST_MAKE_RC': str(rc)}
                result = subprocess.run(['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', script],
                                        env=env, cwd=ROOT, capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, rc, result.stderr)
                self.assertEqual((temp / 'build-logs/build-image.log').read_text(), log)
                annotations = [line for line in result.stdout.splitlines() if line.startswith('::error::')]
                self.assertEqual(len(annotations), int(rc != 0))
                if rc:
                    self.assertIn('make image failed (exit 23):', annotations[0])
                    self.assertIn(expected, annotations[0])
                    if name == 'head SIGPIPE': self.assertNotIn('fixture 40', annotations[0])
                    if name == 'large secondary': self.assertNotIn('fixture 19979', annotations[0])

    def test_pinned_package_download_and_checksum_errors_are_annotated(self):
        script = self.workflow_run_script('- name: Fetch pinned OpenWrt mwan3 packages')
        payload = b'verified artifact'
        digest = hashlib.sha256(payload).hexdigest()
        script = re.sub(r'(?m)^(\S+\.apk) [0-9a-f]{64}$', lambda match: match[1] + ' ' + digest, script)
        stub = '''#!/usr/bin/env python3
import os, sys
from pathlib import Path
args = sys.argv[1:]
root = Path(os.environ['RUNNER_TEMP'])
url = args[-1]
with (root / 'fetch-calls').open('a') as stream: stream.write(url + '\\n')
primary = 'downloads.openwrt.org' in url
mode = os.environ['FETCH_MODE']
if mode == 'both-fail' or (primary and mode in ('mirror', 'bad-mirror')): sys.exit(22)
bad = (primary and mode == 'bad-primary') or (not primary and mode == 'bad-mirror')
Path(args[args.index('-o') + 1]).write_bytes(b'corrupt artifact' if bad else b'verified artifact')
'''
        for mode in ('official', 'mirror', 'bad-primary', 'bad-mirror', 'both-fail', 'skip'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                temp = Path(td)
                (temp / 'packages').mkdir()
                mocks = temp / 'mocks'; mocks.mkdir()
                curl = mocks / 'curl'; curl.write_text(stub); curl.chmod(0o755)
                (temp / 'build-config.json').write_text(json.dumps({'required': [] if mode == 'skip' else ['mwan3']}))
                env = {**os.environ, 'RUNNER_TEMP': td, 'IB_DIR': td, 'OWRT_RELEASE': '25.12.6',
                       'FETCH_MODE': mode, 'PATH': str(mocks) + ':' + os.environ['PATH']}
                result = subprocess.run(['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', script],
                                        env=env, cwd=ROOT, capture_output=True, text=True, timeout=10)
                calls = (temp / 'fetch-calls').read_text().splitlines() if (temp / 'fetch-calls').exists() else []
                assets = list((temp / 'packages').iterdir())
                if mode in ('official', 'mirror'):
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(len(assets), 4)
                    self.assertTrue(all(asset.read_bytes() == payload for asset in assets))
                    checksums = (temp / 'source-checksums.txt').read_text().splitlines()
                    self.assertEqual(len(checksums), 4)
                    self.assertTrue(all(line.startswith(digest + '  ') for line in checksums))
                    self.assertEqual(sum('mirrors.' in call for call in calls), 4 if mode == 'mirror' else 0)
                elif mode == 'skip':
                    self.assertEqual(result.returncode, 0)
                    self.assertEqual(calls, [])
                    self.assertEqual(assets, [])
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(assets, [])
                    self.assertIn('::error::OpenWrt package', result.stdout)
                    self.assertIn('mwan3-2.12.0-r3.apk', result.stdout)
                    if mode == 'both-fail':
                        self.assertIn('download failed from both sources', result.stdout)
                        self.assertEqual(len(calls), 2)
                    else:
                        self.assertIn('SHA256 mismatch', result.stdout)
                        self.assertIn('expected ' + digest, result.stdout)
                        self.assertIn('actual ' + hashlib.sha256(b'corrupt artifact').hexdigest(), result.stdout)
                    if mode == 'bad-primary':
                        self.assertEqual(len(calls), 1, 'a checksum mismatch must not silently try a different copy')

    def test_upstream_marker_lookup_fails_closed(self):
        script = self.workflow_run_script('- id: check')
        mocks = '''curl() {
  [ "$MOCK_MODE" != upstream-network-error ] || return 42
  printf '%s  %s\\n' "$MOCK_UP" "$IB_FILE" > "$RUNNER_TEMP/sha256sums"
}
gh() {
  printf '%s\\n' "$*" >> "$MOCK_CALLS"
  if [ "$1" = api ]; then
    case "$MOCK_MODE" in
      first) return 0 ;;
      api-error|api-network-error) printf '123\\n'; return 41 ;;
      *) printf '123\\n'; return 0 ;;
    esac
  fi
  if [ "$1 $2" = 'release download' ]; then
    case "$MOCK_MODE" in missing-marker|download-error|download-network-error) return 43 ;; esac
    mkdir -p "$RUNNER_TEMP/last"
    printf '%s' "$MOCK_LAST" > "$RUNNER_TEMP/last/ib-source-sha256.txt"
    return 0
  fi
  return 99
}
'''
        cases = [('first', '', 'changed=true\n'), ('same', 'a' * 64 + '\n', 'changed=false\n'),
                 ('different', 'b' * 64 + '\n', 'changed=true\n'), ('uppercase', 'A' * 64 + '\n', 'changed=false\n')]
        cases += [(mode, '', None) for mode in ('api-error', 'api-network-error', 'upstream-network-error',
                                               'missing-marker', 'download-error', 'download-network-error')]
        cases += [('invalid-marker', value, None) for value in ('', 'a' * 63, 'a' * 65, 'g' * 64)]
        for mode, last, expected in cases:
            with self.subTest(mode=mode, last=last), tempfile.TemporaryDirectory() as td:
                temp = Path(td)
                output = temp / 'output'; output.touch()
                calls = temp / 'calls'; calls.touch()
                env = {**os.environ, 'RUNNER_TEMP': td, 'GITHUB_OUTPUT': str(output),
                       'GITHUB_REPOSITORY': 'test/test', 'IB_BASE': 'https://fixture.invalid',
                       'IB_FILE': 'fixture.tar.zst', 'MOCK_MODE': mode, 'MOCK_UP': 'a' * 64,
                       'MOCK_LAST': last, 'MOCK_CALLS': str(calls)}
                result = subprocess.run(['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', mocks + script],
                                        env=env, cwd=ROOT, capture_output=True, text=True, timeout=10)
                if expected is None:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(output.read_text(), '', 'lookup failures must never request a build')
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(output.read_text(), expected)
                if mode == 'first': self.assertNotIn('release download', calls.read_text())
                if mode in ('api-error', 'api-network-error'): self.assertNotIn('release download', calls.read_text())

    def test_syntax(self):
        for path in [ROOT / 'files/etc/init.d/samwaf', ROOT / 'files/etc/uci-defaults/99-samwaf', ROOT / 'files/usr/libexec/samwafctl',
                     ROOT / 'files/etc/uci-defaults/99-openbox',
                     ROOT / 'files/etc/init.d/fan-control', ROOT / 'files/etc/uci-defaults/99-fan-control',
                     ROOT / 'files/usr/libexec/fan-control', ROOT / 'scripts/publish.sh']:
            subprocess.run(['bash' if path.name == 'publish.sh' else 'sh', '-n', str(path)], check=True)
        for path in (ROOT / 'files/etc/init.d/fan-control', ROOT / 'files/etc/uci-defaults/99-fan-control',
                     ROOT / 'files/usr/libexec/fan-control', ROOT / 'files/etc/uci-defaults/99-openbox'):
            self.assertTrue(path.stat().st_mode & 0o111, path)


class DocumentationTests(unittest.TestCase):
    def shell_blocks(self, name):
        return re.findall(r'^```(?:sh|bash)\n(.*?)^```', (ROOT / name).read_text(), re.M | re.S)

    def test_document_shell_blocks_have_valid_syntax(self):
        for name in ('README.md', 'AGENTS.md', 'docs/multiwan.md'):
            for index, script in enumerate(self.shell_blocks(name)):
                with self.subTest(document=name, block=index):
                    result = subprocess.run(['sh', '-n'], input=script, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_pppoe_example_checks_lan_before_any_change(self):
        script = next(block for block in self.shell_blocks('docs/multiwan.md') if 'network.wan.proto=' in block)
        stub = '''uci() {
case "$*" in
  'show network') printf "network.bridge=device\\nnetwork.bridge.name='br-lan'\\n" ;;
  '-q get network.lan.device') printf '%s\\n' br-lan ;;
  '-q get network.bridge.ports') printf '%s\\n' "$LAN_PORTS" ;;
  *) printf 'APPLY %s\\n' "$*" ;;
esac
}
'''
        for ports in ('eth1', 'eth1 eth2', 'eth2'):
            with self.subTest(ports=ports):
                result = subprocess.run(['sh', '-s'], input=stub + script, env={**os.environ, 'LAN_PORTS': ports},
                                        text=True, capture_output=True)
                if ports == 'eth2':
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('APPLY set network.wan.device=eth0', result.stdout)
                    self.assertIn('APPLY set network.wan2.device=eth1', result.stdout)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn('APPLY', result.stdout)

    def test_firewall_example_checks_actual_network_list(self):
        script = next(block for block in self.shell_blocks('docs/multiwan.md') if 'wan_zone=' in block)
        stub = '''uci() {
case "$*" in
  'show firewall') printf "firewall.@zone[3].name='wan'\\n" ;;
  'get firewall.@zone[3].network') printf '%s\\n' 'wan wan2' ;;
  *) printf 'APPLY %s\\n' "$*" ;;
esac
}
'''
        result = subprocess.run(['sh', '-s'], input=stub + script, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('APPLY add_list firewall.@zone[3].network=wan2', result.stdout)
        self.assertIn('wan wan2', result.stdout)
        absent = stub.replace("firewall.@zone[3].name='wan'", "firewall.@zone[3].name='lan'")
        result = subprocess.run(['sh', '-s'], input=absent + script, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('APPLY', result.stdout)

    def test_destination_rule_is_before_the_catch_all(self):
        blocks = self.shell_blocks('docs/multiwan.md')
        base = next(block for block in blocks if 'mwan3.default_rule=rule' in block)
        addition = next(block for block in blocks if 'mwan3.to_mobile=rule' in block)
        script = '\n'.join(line for line in (base + addition).splitlines() if line.startswith('uci '))
        result = subprocess.run(['sh', '-s'], input='uci() { printf "%s\\n" "$*"; };\n' + script,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        rules, destinations = [], {}
        for line in result.stdout.splitlines():
            parts = shlex.split(line)
            if parts[0] == 'set':
                key, value = parts[1].split('=', 1)
                section = key.split('.')[1]
                if value == 'rule' and section not in rules: rules.append(section)
                if key.endswith('.dest_ip'): destinations[section] = value
            elif parts[0] == 'reorder':
                key, index = parts[1].split('=', 1)
                section = key.split('.')[1]
                rules.remove(section)
                rules.insert(int(index), section)
        self.assertEqual(rules, ['to_mobile', 'default_rule'])
        self.assertEqual(destinations, {'default_rule': '0.0.0.0/0', 'to_mobile': '203.0.113.0/24'})
        self.assertLess(result.stdout.index('reorder mwan3.to_mobile=0'), result.stdout.rindex('commit mwan3'))

    def test_default_cleanup_handles_shifting_anonymous_sections(self):
        script = next(block for block in self.shell_blocks('docs/multiwan.md') if 'mwan3.globals=globals' in block)
        cleanup = script.split('uci set mwan3.globals=globals', 1)[0]
        with tempfile.TemporaryDirectory() as td:
            temp = Path(td)
            state = temp / 'sections'
            state.write_text('3')
            stub = temp / 'uci'
            stub.write_text('''#!/usr/bin/env python3
import os, sys
from pathlib import Path
state = Path(os.environ['SECTION_STATE'])
n = int(state.read_text())
args = sys.argv[1:]
if args == ['show', 'mwan3']:
    for index in range(n): print(f'mwan3.@interface[{index}]=interface')
elif args[:2] == ['-q', 'delete']:
    index = int(args[2].split('[')[1].split(']')[0])
    if index >= n: sys.exit(1)
    state.write_text(str(n - 1))
else: sys.exit(1)
''')
            stub.chmod(0o755)
            result = subprocess.run(['sh', '-s'], input=cleanup, env={**os.environ, 'PATH': td + ':' + os.environ['PATH'],
                                    'SECTION_STATE': str(state)}, text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(state.read_text(), '0')


class FanControlTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        fan = self.root / 'sys/class/hwmon/hwmon11'
        other = self.root / 'sys/class/hwmon/hwmon3'
        fan.mkdir(parents=True)
        other.mkdir(parents=True)
        (other / 'name').write_text('r8169_4_4100:00\n')
        (fan / 'name').write_text('pwmfan\n')
        self.pwm = fan / 'pwm1'
        self.pwm.write_text('255\n')
        self.zones = []
        for index, kind in enumerate(('bigcore0-thermal', 'package-thermal', 'drivetemp')):
            zone = self.root / 'sys/class/thermal' / f'thermal_zone{index}'
            zone.mkdir(parents=True)
            (zone / 'type').write_text(kind + '\n')
            (zone / 'temp').write_text('40000\n')
            self.zones.append(zone / 'temp')
        self.command = [*shlex.split(os.environ.get('TEST_SHELL', 'sh')), str(ROOT / 'files/usr/libexec/fan-control')]

    def set_temperatures(self, hottest, coolest=None):
        self.zones[0].write_text(f'{coolest if coolest is not None else hottest - 1000}\n')
        self.zones[1].write_text(f'{hottest}\n')
        self.zones[2].write_text('120000\n')

    def run_once(self):
        return subprocess.run(self.command + ['run'], env={**os.environ, 'FAN_CONTROL_ROOT': str(self.root), 'FAN_CONTROL_ONCE': '1'},
                              capture_output=True, text=True, timeout=10)

    def test_speed_follows_the_hottest_soc_zone(self):
        for temperature, speed in ((40000, '80'), (44999, '80'), (45000, '128'), (50000, '128'),
                                   (59999, '128'), (60000, '180'), (65000, '180'), (69999, '180'),
                                   (70000, '255'), (72000, '255'), (95000, '255')):
            with self.subTest(temperature=temperature):
                self.set_temperatures(temperature)
                result = self.run_once()
                self.assertEqual((result.returncode, self.pwm.read_text().strip()), (0, speed))

    def test_unreadable_input_runs_the_fan_at_full_speed(self):
        self.set_temperatures(40000)
        self.pwm.write_text('80\n')
        self.zones[0].write_text('N/A\n')
        self.zones[1].write_text('50000\n')
        self.assertEqual(self.run_once().returncode, 1, 'any unreadable chip zone must fail safe')
        self.assertEqual(self.pwm.read_text().strip(), '255')
        self.zones[1].write_text('N/A\n')
        self.assertEqual(self.run_once().returncode, 1)
        self.assertEqual(self.pwm.read_text().strip(), '255')
        self.zones[0].write_text('45000\n')
        (self.root / 'sys/class/hwmon/hwmon11/name').write_text('something-else\n')
        self.assertEqual(self.run_once().returncode, 1)

    def test_speed_only_drops_after_the_temperature_fell_further(self):
        self.set_temperatures(76000)
        helper = self.root / 'tick.sh'
        state, log = self.root / 'state', self.root / 'log'
        state.write_text('0\n')
        zone_paths = ' '.join(f'"{path}"' for path in self.zones[:2])
        helper.write_text(f'''#!/bin/sh
n=$(cat "{state}")
echo $((n + 1)) > "{state}"
case "$n" in 0) t=65000 ;; 1) t=64999 ;; 2) t=55000 ;; 3) t=54999 ;; 4) t=40000 ;; *) t=39999 ;; esac
for zone in {zone_paths}; do echo "$t" > "$zone"; done
echo "$(cat "{self.pwm}")" >> "{log}"
[ "$n" -lt 6 ] || kill "$PPID"
''')
        helper.chmod(0o755)
        result = subprocess.run(self.command + ['run'], env={**os.environ, 'FAN_CONTROL_ROOT': str(self.root), 'FAN_CONTROL_SLEEP': str(helper)},
                                capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(log.read_text().split(), ['255', '255', '180', '180', '128', '128', '80'])
        self.assertEqual(self.pwm.read_text().strip(), '255')

    def test_signal_exit_restores_full_speed(self):
        self.set_temperatures(40000)
        helper = self.root / 'signal.sh'
        for signum in ('HUP', 'INT', 'TERM'):
            with self.subTest(signal=signum):
                helper.write_text(f'#!/bin/sh\nkill -{signum} "$PPID"\n')
                helper.chmod(0o755)
                result = subprocess.run(self.command + ['run'], env={**os.environ, 'FAN_CONTROL_ROOT': str(self.root),
                                        'FAN_CONTROL_SLEEP': str(helper)}, capture_output=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.pwm.read_text().strip(), '255')

    def test_term_interrupts_real_sleep_and_restores_full_speed(self):
        self.set_temperatures(40000)
        process = subprocess.Popen(self.command + ['run'], env={**os.environ, 'FAN_CONTROL_ROOT': str(self.root)},
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 5
            while self.pwm.read_text().strip() != '80' and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(self.pwm.read_text().strip(), '80')
            time.sleep(0.05)
            process.terminate()
            process.communicate(timeout=2)
            self.assertNotEqual(process.returncode, 0)
            self.assertEqual(self.pwm.read_text().strip(), '255')
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=15)

    def test_disappearing_chip_zone_fails_safe(self):
        helper = self.root / 'remove-zone.sh'
        log = self.root / 'failed-pwm'
        zone = self.zones[0].parent
        helper.write_text(f'''#!/bin/sh
if [ -d "{zone}" ]; then
  rm -rf "{zone}"
else
  cat "{self.pwm}" > "{log}"
  kill "$PPID"
fi
''')
        helper.chmod(0o755)
        for initial_reading in ('40000', 'N/A'):
            with self.subTest(initial=initial_reading):
                zone.mkdir(exist_ok=True)
                (zone / 'type').write_text('bigcore0-thermal\n')
                self.set_temperatures(40000)
                self.zones[0].write_text(initial_reading)
                result = subprocess.run(self.command + ['run'], env={**os.environ, 'FAN_CONTROL_ROOT': str(self.root),
                                        'FAN_CONTROL_SLEEP': str(helper)}, capture_output=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(log.read_text().strip(), '255')

    def test_pwm_write_failures_are_reported(self):
        self.set_temperatures(40000)
        self.pwm.unlink()
        self.pwm.symlink_to('/dev/full')
        for command in ('run', 'full'):
            with self.subTest(command=command):
                result = subprocess.run(self.command + [command], env={**os.environ, 'FAN_CONTROL_ROOT': str(self.root),
                                        'FAN_CONTROL_ONCE': '1'}, capture_output=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
        self.pwm.unlink()
        result = subprocess.run(self.command + ['full'], env={**os.environ, 'FAN_CONTROL_ROOT': str(self.root)}, capture_output=True)
        self.assertNotEqual(result.returncode, 0)

    def test_clean_boot_enables_service_but_upgrade_preserves_choice(self):
        init = self.root / 'init'
        calls = self.root / 'calls'
        init.write_text(f'#!/bin/sh\nprintf "%s\\n" "$1" >> "{calls}"\n')
        init.chmod(0o755)
        script = (ROOT / 'files/etc/uci-defaults/99-fan-control').read_text()
        script = script.replace('/etc/init.d/fan-control', str(init)).replace('/usr/libexec/fan-control', str(init))
        script = script.replace('/etc/uci-defaults/.upgrading', str(self.root / 'upgrading'))
        result = subprocess.run(['sh', '-s'], input=script, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(calls.read_text().split(), ['enable', 'start'])
        calls.write_text('')
        (self.root / 'upgrading').touch()
        result = subprocess.run(['sh', '-s'], input=script, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(calls.read_text(), '')

    def test_readme_pwm_table_matches_runtime(self):
        readme = (ROOT / 'README.md').read_text()
        rows = re.findall(r'^\| (低于 45 °C|45 °C 到 60 °C|60 °C 到 70 °C|70 °C 及以上) \| (\d+) \|$', readme, re.M)
        self.assertEqual(len(rows), 4)
        for (label, pwm), temperature in zip(rows, (40000, 50000, 65000, 72000)):
            with self.subTest(label=label):
                self.set_temperatures(temperature)
                self.assertEqual(self.run_once().returncode, 0)
                self.assertEqual(self.pwm.read_text().strip(), pwm)

    def test_full_mode_and_bad_invocation(self):
        self.pwm.write_text('80\n')
        self.assertEqual(subprocess.run(self.command + ['full'], env={**os.environ, 'FAN_CONTROL_ROOT': str(self.root)}, capture_output=True).returncode, 0)
        self.assertEqual(self.pwm.read_text().strip(), '255')
        self.assertEqual(subprocess.run(self.command, capture_output=True).returncode, 2)


class ReleaseTests(unittest.TestCase):
    def test_attempt_tags_commit_binding_and_marker_order(self):
        with tempfile.TemporaryDirectory() as td:
            temp = Path(td)
            out = temp / 'out'; out.mkdir()
            mock = temp / 'mocks'; mock.mkdir()
            (out / 'test-squashfs-sysupgrade.img.gz').write_bytes(b'firmware')
            (out / 'ib-source-sha256.txt').write_text('a' * 64 + '\n')
            (out / 'SHA256SUMS.txt').write_text(''.join(build.checksum(p) + '  ' + p.name + '\n' for p in out.iterdir()))
            stub = '''#!/usr/bin/env python3
import json, os, shutil, sys
from pathlib import Path
args = sys.argv[1:]
root = Path(os.environ['GITHUB_WORKSPACE'])
with (root / 'calls').open('a') as stream: stream.write(json.dumps(args) + '\\n')
if args[:2] == ['release', 'view']:
    if '--json' not in args: sys.exit(1)
    if os.environ.get('FAIL_RELEASE_LISTING'):
        print('partially-listed-old-asset.img.gz')
        sys.exit(37)
    state = root / 'firmware-assets'
    for name in (state.read_text().splitlines() if state.exists() else []): print(name)
if args[:2] == ['release', 'delete-asset']:
    state = root / 'firmware-assets'
    state.write_text(''.join(name + '\\n' for name in state.read_text().splitlines() if name != args[3]))
if args[:2] == ['release', 'download']:
    if os.environ.get('FAIL_RELEASE_DOWNLOAD'): sys.exit(1)
    dest = Path(args[args.index('--dir') + 1])
    for source in (root / 'out').iterdir():
        if source.name == 'ib-source-sha256.txt':
            if os.environ.get('OLD_RELEASE_MARKER'): (dest / source.name).write_text('b' * 64 + '\\n')
        elif source.name != os.environ.get('MISSING_RELEASE_ASSET'):
            shutil.copyfile(source, dest / source.name)
    if os.environ.get('EXTRA_RELEASE_ASSET'):
        (dest / os.environ['EXTRA_RELEASE_ASSET']).write_bytes(b'stale firmware')
    if os.environ.get('CORRUPT_RELEASE_ASSET'):
        (dest / os.environ['CORRUPT_RELEASE_ASSET']).write_bytes(b'corrupt firmware')
if args[:2] == ['release', 'upload']:
    with (root / 'firmware-assets').open('a') as stream:
        for name in args[args.index('--clobber') + 1:]: stream.write(name + '\\n')
'''
            (mock / 'gh').write_text(stub); (mock / 'gh').chmod(0o755)
            env = {**os.environ, 'PATH': str(mock) + ':' + os.environ['PATH'], 'GITHUB_WORKSPACE': td,
                   'RUNNER_TEMP': td, 'GITHUB_REPOSITORY': 'test/test', 'GITHUB_SHA': 'b' * 40,
                   'IB_SHA': 'a' * 64, 'GITHUB_RUN_NUMBER': '101'}
            tags = []
            stale = 'old-board-squashfs-sysupgrade.img.gz'
            for attempt in ('1', '2'):
                (temp / 'calls').write_text('')
                result = subprocess.run(['bash', str(ROOT / 'scripts/publish.sh')], env={**env, 'GITHUB_RUN_ATTEMPT': attempt, 'OLD_RELEASE_MARKER': '1' if attempt == '2' else ''}, cwd=ROOT, capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = [json.loads(line) for line in (temp / 'calls').read_text().splitlines()]
                create = next(call for call in calls if call[:2] == ['release', 'create'])
                self.assertEqual(create[create.index('--target') + 1], env['GITHUB_SHA'])
                self.assertIn('--draft', create)
                tags.append(create[2])
                self.assertEqual(calls[-1][-1], 'ib-source-sha256.txt')
                listing = next(i for i, call in enumerate(calls) if call[:3] == ['release', 'view', 'firmware'] and '--json' in call)
                upload = next(i for i, call in enumerate(calls) if call[:3] == ['release', 'upload', 'firmware'])
                download = next(i for i, call in enumerate(calls) if call[:3] == ['release', 'download', 'firmware'])
                latest = next(i for i, call in enumerate(calls) if call[:3] == ['release', 'edit', 'firmware'] and '--latest' in call)
                self.assertLess(listing, upload)
                self.assertLess(upload, download)
                self.assertLess(download, latest)
                self.assertLess(latest, len(calls) - 1)
                self.assertNotIn('ib-source-sha256.txt', calls[upload])
                deleted = [call[3] for call in calls if call[:3] == ['release', 'delete-asset', 'firmware']]
                if attempt == '1':
                    self.assertEqual(deleted, [], 'a fresh release has nothing to clean')
                    with (temp / 'firmware-assets').open('a') as stream: stream.write(stale + '\n')
                else:
                    self.assertEqual(deleted, [stale], 'only renamed assets are removed')
                    self.assertNotIn(stale, (temp / 'firmware-assets').read_text())
            self.assertNotEqual(*tags)
            failures = ({'FAIL_RELEASE_DOWNLOAD': '1'}, {'FAIL_RELEASE_LISTING': '1'},
                        {'EXTRA_RELEASE_ASSET': stale}, {'EXTRA_RELEASE_ASSET': '.hidden-old-asset'},
                        {'MISSING_RELEASE_ASSET': 'test-squashfs-sysupgrade.img.gz'},
                        {'MISSING_RELEASE_ASSET': 'SHA256SUMS.txt'},
                        {'CORRUPT_RELEASE_ASSET': 'test-squashfs-sysupgrade.img.gz'},
                        {'MISSING_RELEASE_ASSET': 'SHA256SUMS.txt', 'EXTRA_RELEASE_ASSET': stale})
            for failure in failures:
                with self.subTest(failure=failure):
                    (temp / 'calls').write_text('')
                    result = subprocess.run(['bash', str(ROOT / 'scripts/publish.sh')],
                                            env={**env, 'GITHUB_RUN_ATTEMPT': '3', **failure}, cwd=ROOT,
                                            capture_output=True, text=True, timeout=20)
                    self.assertNotEqual(result.returncode, 0)
                    calls = [json.loads(line) for line in (temp / 'calls').read_text().splitlines()]
                    self.assertFalse(any(call[:3] == ['release', 'upload', 'firmware'] and call[-1] == 'ib-source-sha256.txt' for call in calls))
                    self.assertFalse(any(call[:3] == ['release', 'edit', 'firmware'] for call in calls))
                    if 'FAIL_RELEASE_LISTING' in failure:
                        self.assertEqual(result.returncode, 37)
                        self.assertFalse(any(call[:3] in (['release', 'delete-asset', 'firmware'], ['release', 'upload', 'firmware']) for call in calls))
                    if 'EXTRA_RELEASE_ASSET' in failure and 'MISSING_RELEASE_ASSET' not in failure:
                        self.assertIn('Remote release asset set differs', result.stderr)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for directory in ('usr/bin', 'opt/samwaf/data', 'usr/share/samwaf', 'var/lock', 'mocks'):
            (self.root / directory).mkdir(parents=True)
        self.state = self.root / 'state.json'
        self.state.write_text(json.dumps({'port': '26666', 'running': True, 'enabled': True}))
        self.binary = self.root / 'usr/bin/samwaf'; self.binary.write_bytes(b'OLD_BINARY'); self.binary.chmod(0o755)
        (self.root / 'usr/share/samwaf/VERSION').write_text('v1.3.24')
        (self.root / 'opt/samwaf/data/database').write_text('original')
        for name in ('uci', 'ubus', 'jsonfilter', 'init', 'curl', 'hexdump', 'sleep', 'cp', 'mv', 'tar', 'rm'):
            path = self.root / 'mocks' / name
            path.write_text(f'#!/bin/sh\nexec python3 "{ROOT / "tests/runtime_stub.py"}" {name} "$@"\n')
            path.chmod(0o755)
        jshn = self.root / 'jshn.sh'
        script = f'json_cmd() {{ JSON=$(printf "%s" "$JSON" | python3 "{ROOT / "tests/runtime_stub.py"}" json "$@"); }}\n'
        script += 'json_init() { JSON=\'{"value":{},"stack":[]}\'; };\n'
        for kind in ('string', 'int', 'boolean', 'null', 'array', 'object'):
            script += f'json_add_{kind}() {{ json_cmd {kind} "$@"; }};\n'
        script += 'json_close_array() { json_cmd close; }; json_close_object() { json_cmd close; };\n'
        script += f'json_dump() {{ printf "%s" "$JSON" | python3 "{ROOT / "tests/runtime_stub.py"}" json dump; }}\n'
        jshn.write_text(script)
        helper = (ROOT / 'files/usr/libexec/samwafctl').read_text()
        for old, new in {'/usr/share/libubox/jshn.sh': str(jshn), '/usr/bin/samwaf': str(self.binary),
                         '/opt/samwaf': str(self.root / 'opt/samwaf'), '/etc/init.d/samwaf': str(self.root / 'mocks/init'),
                         '/usr/share/samwaf/VERSION': str(self.root / 'usr/share/samwaf/VERSION'),
                         '/var/lock/samwafctl.lock': str(self.root / 'var/lock/ctl.lock')}.items():
            helper = helper.replace(old, new)
        # Standalone BusyBox ash prefers applets over PATH; functions keep fault injection active.
        wrappers = ''.join(f'{name}() {{ "{self.root / "mocks" / name}" "$@"; }}\n'
                           for name in ('cp', 'mv', 'tar', 'rm'))
        helper = helper.replace('#!/bin/sh\n', '#!/bin/sh\n' + wrappers, 1)
        self.helper = self.root / 'helper'; self.helper.write_text(helper)
        self.env = {**os.environ, 'TEST_ROOT': str(self.root), 'PATH': str(self.root / 'mocks') + ':' + os.environ['PATH']}
        binary = bytearray(120)
        binary[:7] = b'\x7fELF\x02\x01\x01'
        struct.pack_into('<HH', binary, 16, 2, 183)
        struct.pack_into('<Q', binary, 32, 64)
        struct.pack_into('<HH', binary, 54, 56, 1)
        struct.pack_into('<I', binary, 64, 1)
        binary.extend(b'NEW_BINARY')
        self.new_binary = bytes(binary)
        self.make_archive(self.new_binary)

    def make_archive(self, binary):
        with tarfile.open(self.root / 'download.tar.gz', 'w:gz') as archive:
            member = tarfile.TarInfo('SamWafLinux_arm64'); member.size = len(binary)
            archive.addfile(member, io.BytesIO(binary))
        digest = hashlib.sha256((self.root / 'download.tar.gz').read_bytes()).hexdigest()
        (self.root / 'checksums').write_text(digest + '  SamWaf_Linux_arm64 v1.3.25.tar.gz\n')

    def run_helper(self, *args, **env):
        return subprocess.run([*shlex.split(os.environ.get('TEST_SHELL', 'sh')), str(self.helper), *args], env={**self.env, **env}, text=True, capture_output=True, timeout=45)

    def test_port_validation_and_json(self):
        for value in ('', '0', '65536', '99999999999999999999', '12;echo'):
            result = self.run_helper('set_port', value)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(json.loads(result.stdout)['ok'])
        result = self.run_helper('set_port', '08080')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['port'], 8080)

    def test_uci_failure(self):
        result = self.run_helper('set_port', '8080', FAIL_COMMIT='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(json.loads(result.stdout)['ok'])
        self.assertEqual(json.loads(self.state.read_text())['port'], '26666')

    def test_port_rollback(self):
        result = self.run_helper('set_port', '8080', BAD_PORT='8080')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(self.state.read_text())['port'], '26666')
        self.assertTrue(json.loads(self.state.read_text())['running'])

    def test_status_json_escaping(self):
        (self.root / 'usr/share/samwaf/VERSION').write_text('version"\\\n')
        result = self.run_helper('status')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('"', json.loads(result.stdout)['version'])

    def test_upgrade_launch_and_worker_exclusion(self):
        result = self.run_helper('upgrade', '1.3.25')
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads(self.state.read_text())
        self.assertEqual(state['launch']['instances']['worker']['command'][-1], 'v1.3.25')
        self.assertNotEqual(self.run_helper('stop').returncode, 0)
        self.assertNotEqual(self.run_helper('upgrade', 'v1.3.25').returncode, 0)

    def test_lock_blocks_concurrent_controls(self):
        import fcntl
        with (self.root / 'var/lock/ctl.lock').open('w') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.run_helper('set_port', '8080')
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(json.loads(result.stdout)['ok'])
        self.assertEqual(json.loads(self.state.read_text())['port'], '26666')

    def test_bad_checksum_and_dynamic_elf(self):
        (self.root / 'checksums').write_text('0' * 64 + '  Linux_arm64\n')
        self.assertNotEqual(self.run_helper('_upgrade', 'v1.3.25').returncode, 0)
        self.assertEqual(self.binary.read_bytes(), b'OLD_BINARY')
        dynamic = bytearray(self.new_binary)
        struct.pack_into('<I', dynamic, 64, 3)
        self.make_archive(dynamic)
        self.assertNotEqual(self.run_helper('_upgrade', 'v1.3.25').returncode, 0)
        self.assertEqual(self.binary.read_bytes(), b'OLD_BINARY')

    def test_launch_failure_reports_error(self):
        result = self.run_helper('upgrade', 'v1.3.25', FAIL_LAUNCH='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(json.loads(result.stdout)['ok'])

    def test_invalid_worker_and_argument_count(self):
        self.assertNotEqual(self.run_helper('_upgrade', '../../file').returncode, 0)
        self.assertNotEqual(self.run_helper('set_port', '1234', 'extra').returncode, 0)

    def prepare_upgrade_state(self, was_running):
        self.state.write_text(json.dumps({'port': '26666', 'running': was_running, 'enabled': True}))
        self.binary.write_bytes(b'OLD_BINARY')
        (self.root / 'usr/share/samwaf/VERSION').write_text('v1.3.24')
        workdir = self.root / 'opt/samwaf'
        shutil.rmtree(workdir)
        (workdir / 'data').mkdir(parents=True)
        (workdir / 'data/database').write_text('original')

    def assert_upgrade_restored(self, was_running):
        self.assertEqual(self.binary.read_bytes(), b'OLD_BINARY')
        self.assertEqual((self.root / 'opt/samwaf/data/database').read_text(), 'original')
        self.assertEqual((self.root / 'usr/share/samwaf/VERSION').read_text(), 'v1.3.24')
        state = json.loads(self.state.read_text())
        self.assertEqual(state['running'], was_running)
        self.assertTrue(state['enabled'])
        directory = self.root / 'opt/samwaf/.upgrade'
        self.assertEqual((directory / 'result').read_text().strip(), 'fail')
        self.assertEqual(list(directory.glob('work.*')), [])
        self.assertIn('已恢复原版本及原运行状态', (directory / 'upgrade.log').read_text())
        self.assertNotIn('升级完成', (directory / 'upgrade.log').read_text())

    def check_upgrade_rejects_symlinks(self, nested):
        external = self.root / 'external'
        external.mkdir()
        (external / 'database').write_text('external database')
        (external / 'key').write_text('external key')
        for was_running in (True, False):
            for member in ('conf', 'data', 'ssl'):
                for kind in ('directory', 'file', 'dangling'):
                    with self.subTest(running=was_running, member=member, kind=kind):
                        self.prepare_upgrade_state(was_running)
                        link = self.root / 'opt/samwaf' / member
                        if nested:
                            link = link / '.hidden' / '..nested' / 'linked'
                            link.parent.mkdir(parents=True)
                        elif link.exists():
                            shutil.rmtree(link)
                        target = external if kind == 'directory' else external / ('key' if kind == 'file' else 'missing')
                        link.symlink_to(target)
                        result = self.run_helper('_upgrade', 'v1.3.25', FAIL_NEW_START='1')
                        self.assertNotEqual(result.returncode, 0)
                        self.assertTrue(link.is_symlink())
                        self.assertEqual(link.readlink(), target)
                        self.assertEqual((external / 'database').read_text(), 'external database')
                        self.assertEqual((external / 'key').read_text(), 'external key')
                        self.assertFalse((external / 'missing').exists())
                        if nested or member != 'data':
                            self.assertEqual((self.root / 'opt/samwaf/data/database').read_text(), 'original')
                        self.assertEqual(self.binary.read_bytes(), b'OLD_BINARY')
                        self.assertEqual((self.root / 'usr/share/samwaf/VERSION').read_text(), 'v1.3.24')
                        state = json.loads(self.state.read_text())
                        self.assertEqual(state['running'], was_running)
                        self.assertTrue(state['enabled'])
                        self.assertEqual(state['phases'], ['result'])
                        directory = self.root / 'opt/samwaf/.upgrade'
                        self.assertEqual((directory / 'result').read_text().strip(), 'fail')
                        log = (directory / 'upgrade.log').read_text()
                        self.assertIn('升级拒绝', log)
                        self.assertIn('符号链接', log)
                        self.assertIn(str(link), log)
                        self.assertNotIn('下载', log)
                        self.assertEqual(list(directory.glob('work.*')), [])

    def test_upgrade_rejects_root_symlinks_without_touching_service_or_data(self):
        self.check_upgrade_rejects_symlinks(nested=False)

    def test_upgrade_rejects_nested_symlinks_without_touching_service_or_data(self):
        self.check_upgrade_rejects_symlinks(nested=True)

    def test_upgrade_term_after_replace_restores_old_program(self):
        for was_running in (True, False):
            with self.subTest(running=was_running):
                self.prepare_upgrade_state(was_running)
                result = self.run_helper('_upgrade', 'v1.3.25', SIGNAL_PHASE='replace')
                self.assertNotEqual(result.returncode, 0)
                self.assert_upgrade_restored(was_running)
                phases = json.loads(self.state.read_text())['phases']
                self.assertIn('binary_move', phases)
                self.assertNotIn('new_start', phases)

    def test_upgrade_mv_failure_restores_original_state(self):
        for was_running in (True, False):
            with self.subTest(running=was_running):
                self.prepare_upgrade_state(was_running)
                result = self.run_helper('_upgrade', 'v1.3.25', FAIL_PHASE='replace')
                self.assertNotEqual(result.returncode, 0)
                self.assert_upgrade_restored(was_running)
                phases = json.loads(self.state.read_text())['phases']
                self.assertIn('binary_move', phases)
                self.assertNotIn('new_start', phases)

    def test_upgrade_incomplete_backup_never_replaces_program(self):
        for was_running in (True, False):
            with self.subTest(running=was_running):
                self.prepare_upgrade_state(was_running)
                result = self.run_helper('_upgrade', 'v1.3.25', FAIL_PHASE='backup')
                self.assertNotEqual(result.returncode, 0)
                self.assert_upgrade_restored(was_running)
                self.assertNotIn('replace', json.loads(self.state.read_text())['phases'])

    def test_upgrade_repeated_signals_do_not_interrupt_rollback(self):
        for was_running in (True, False):
            with self.subTest(running=was_running):
                self.prepare_upgrade_state(was_running)
                phases = 'stop,binary_copy,binary_move,data_remove,data,version,start,health,result'
                result = self.run_helper('_upgrade', 'v1.3.25', FAIL_NEW_START='1', SIGNAL_PHASE=phases)
                self.assertNotEqual(result.returncode, 0)
                self.assert_upgrade_restored(was_running)
                seen = json.loads(self.state.read_text())['phases']
                expected = phases.split(',') if was_running else phases.replace(',start,health', '').split(',')
                self.assertTrue(set(expected).issubset(seen), seen)
                self.assertEqual(seen.count('binary_move'), 1)

    def test_upgrade_term_after_success_flag_still_rolls_back(self):
        helper = self.helper.read_text()
        self.assertIn('\tresult=0\n', helper)
        self.helper.write_text(helper.replace('\tresult=0\n', '\tresult=0\n\tkill -TERM $$\n'))
        for was_running in (True, False):
            with self.subTest(running=was_running):
                self.prepare_upgrade_state(was_running)
                result = self.run_helper('_upgrade', 'v1.3.25')
                self.assertNotEqual(result.returncode, 0)
                self.assert_upgrade_restored(was_running)

    def test_upgrade_restore_failure_keeps_backup_and_never_claims_success(self):
        for phase in ('stop', 'binary_copy', 'binary_move', 'data_remove', 'data', 'version', 'start', 'health'):
            with self.subTest(phase=phase):
                self.prepare_upgrade_state(True)
                result = self.run_helper('_upgrade', 'v1.3.25', FAIL_NEW_START='1', FAIL_PHASE=phase,
                                         SIGNAL_PHASE='binary_copy,binary_move,data_remove,data,version,start,health,result')
                self.assertNotEqual(result.returncode, 0)
                directory = self.root / 'opt/samwaf/.upgrade'
                self.assertEqual((directory / 'result').read_text().strip(), 'fail')
                backups = list(directory.glob('work.*'))
                self.assertEqual(len(backups), 1)
                work = backups[0]
                self.assertEqual((work / 'samwaf.old').read_bytes(), b'OLD_BINARY')
                self.assertEqual((work / 'version').read_text(), 'v1.3.24')
                with tarfile.open(work / 'data.tar.gz', 'r:gz') as archive:
                    self.assertEqual(archive.extractfile('data/database').read(), b'original')
                log = (directory / 'upgrade.log').read_text()
                self.assertIn('手工恢复', log)
                self.assertIn(str(work), log)
                self.assertNotIn('已恢复原版本及原运行状态', log)
                self.assertNotIn('升级完成', log)

    def test_upgrade_result_write_failure_keeps_backup_without_success_log(self):
        for was_running in (True, False):
            with self.subTest(running=was_running):
                self.prepare_upgrade_state(was_running)
                result = self.run_helper('_upgrade', 'v1.3.25', FAIL_PHASE='result')
                self.assertNotEqual(result.returncode, 0)
                directory = self.root / 'opt/samwaf/.upgrade'
                self.assertFalse((directory / 'result').exists())
                backups = list(directory.glob('work.*'))
                self.assertEqual(len(backups), 1)
                self.assertEqual((backups[0] / 'samwaf.old').read_bytes(), b'OLD_BINARY')
                with tarfile.open(backups[0] / 'data.tar.gz', 'r:gz') as archive:
                    self.assertEqual(archive.extractfile('data/database').read(), b'original')
                self.assertEqual(json.loads(self.state.read_text())['running'], was_running)
                log = (directory / 'upgrade.log').read_text()
                self.assertIn('无法记录升级结果', log)
                self.assertIn(str(backups[0]), log)
                self.assertNotIn('升级完成', log)

    def test_upgrade_success(self):
        result = self.run_helper('_upgrade', 'v1.3.25')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.binary.read_bytes(), self.new_binary)
        self.assertEqual((self.root / 'opt/samwaf/.upgrade/result').read_text().strip(), 'ok')
        self.assertEqual((self.root / 'usr/share/samwaf/VERSION').read_text().strip(), 'v1.3.25')

    def test_upgrade_rolls_back_binary_and_database(self):
        result = self.run_helper('_upgrade', 'v1.3.25', FAIL_NEW_START='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.binary.read_bytes(), b'OLD_BINARY')
        self.assertEqual((self.root / 'opt/samwaf/data/database').read_text(), 'original')
        self.assertEqual((self.root / 'usr/share/samwaf/VERSION').read_text(), 'v1.3.24')
        self.assertTrue(json.loads(self.state.read_text())['running'])
        self.assertEqual((self.root / 'opt/samwaf/.upgrade/result').read_text().strip(), 'fail')

    def test_bad_elf_and_download_do_not_stop_service(self):
        self.make_archive(b'not an ELF')
        for env in ({}, {'FAIL_DOWNLOAD': '1'}):
            result = self.run_helper('_upgrade', 'v1.3.25', **env)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(self.binary.read_bytes(), b'OLD_BINARY')
            self.assertTrue(json.loads(self.state.read_text())['running'])

    def test_upgrade_preserves_stopped_state(self):
        state = json.loads(self.state.read_text()); state['running'] = False; self.state.write_text(json.dumps(state))
        self.assertEqual(self.run_helper('_upgrade', 'v1.3.25').returncode, 0)
        self.assertFalse(json.loads(self.state.read_text())['running'])

    def test_dead_worker_reports_failure(self):
        directory = self.root / 'opt/samwaf/.upgrade'; directory.mkdir()
        (directory / 'result').write_text('pending')
        result = self.run_helper('upgrade_status')
        self.assertFalse(json.loads(result.stdout)['done'])


if __name__ == '__main__':
    unittest.main()
