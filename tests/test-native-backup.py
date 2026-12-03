#!/usr/bin/env python3
"""Exercise native recovery bundle creation with local Docker fixtures."""
import gzip
import hashlib
import importlib.machinery
import importlib.util
import io
import os
import subprocess
import json
from pathlib import Path
import tarfile
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

SCRIPT = Path(__file__).resolve().parents[1] / 'overlay/usr/local/sbin/turnkey-discourse-backup'
loader = importlib.machinery.SourceFileLoader('discourse_backup', str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
backup = importlib.util.module_from_spec(spec)
loader.exec_module(backup)


def archive(entries):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w') as tar:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return output.getvalue()


class FakeProcess:
    def __init__(self, data):
        self.stdout = io.BytesIO(data)
        self.returncode = None
    def wait(self):
        self.returncode = 0
        return 0
    def poll(self):
        return self.returncode
    def kill(self):
        self.returncode = -9


class NativeBundleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.out = root / 'bundle'
        self.backups = root / 'native'
        self.backups.mkdir()
        self.lock = root / 'lock'
        self.config = root / 'app.yml'
        self.state = root / 'network.json'
        self.hold = root / 'mail-hold'
        self.config.write_text(yaml.safe_dump({'env': {'DISCOURSE_SMTP_ADDRESS': '172.30.0.1', 'DISCOURSE_SMTP_PORT': 2526}, 'volumes': [
            {'volume': {'host': '/var/discourse/shared/standalone', 'guest': '/shared'}},
            {'volume': {'host': '/var/discourse/shared/standalone/log/var-log', 'guest': '/var/log'}},
        ]}))
        self.net = {'subnet': '172.30.0.0/24', 'gateway': '172.30.0.1',
                    'range': '172.30.0.128/25', 'address': '172.30.0.2'}
        self.state.write_text(json.dumps(self.net))
        image_config = b'{"architecture":"amd64","os":"linux"}'
        self.image_id = 'sha256:' + hashlib.sha256(image_config).hexdigest()
        config_name = self.image_id[7:] + '.json'
        manifest = [{'Config': config_name, 'RepoTags': ['local_discourse/app:latest'],
                     'Layers': ['layer/layer.tar']}]
        self.image = archive({config_name: image_config, 'layer/layer.tar': b'layer',
                              'manifest.json': json.dumps(manifest).encode()})
        self.native = gzip.compress(archive({'dump.sql.gz': gzip.compress(b'CREATE TABLE sample(id int);'),
                                             'uploads/default/original/test.png': b'png'}))
        case = self
        class Service:
            CONFIG = case.config
            STATE = case.state
            MAIL_HOLD = case.hold
            NETWORK = 'turnkey-discourse'
            APP_IMAGE = 'local_discourse/app:latest'
            @staticmethod
            def network_info():
                return case.net.copy()
            @staticmethod
            def run(*args, capture=False):
                if args[1:] == ('image', 'inspect', Service.APP_IMAGE):
                    return json.dumps([{'Id': case.image_id}])
                if args[1:] == ('network', 'inspect', Service.NETWORK):
                    return json.dumps([{'Id': 'network-1'}])
                if args[1:] == ('inspect', 'app'):
                    return json.dumps([{'State': {'Running': True}, 'Image': case.image_id,
                        'Mounts': [{'Destination': '/shared', 'Source': '/var/discourse/shared/standalone'},
                                   {'Destination': '/var/log', 'Source': '/var/discourse/shared/standalone/log/var-log'}],
                        'NetworkSettings': {'Networks': {Service.NETWORK: {'NetworkID': 'network-1',
                                                                           'IPAddress': case.net['address']}}}}])
                raise AssertionError(args)
        self.service = Service

    def run_create(self, bad_native=False):
        def run(args, **kwargs):
            self.assertEqual(args[:5], ['docker', 'exec', 'app', 'discourse', 'backup'])
            self.assertEqual(args[-1], '--s3-uploads')
            (self.backups / (args[5] + '-v2026-12-0-latest-20261126120000.tar.gz')).write_bytes(b'broken' if bad_native else self.native)
        with patch.object(backup, 'BACKUPS', self.backups), patch.object(backup, 'LOCK', self.lock), \
             patch.object(backup, 'service_module', return_value=self.service), \
             patch.object(backup.subprocess, 'run', side_effect=run), \
             patch.object(backup.subprocess, 'Popen', side_effect=lambda *a, **k: FakeProcess(self.image)):
            backup.create(self.out)

    def test_create_verify_and_tamper(self):
        self.run_create()
        self.assertEqual(backup.verify(self.out), self.image_id)
        self.assertEqual(set(p.name for p in self.out.iterdir()), set(backup.FILES) | {'manifest.json'})
        (self.out / 'backup.tar.gz').write_bytes(b'tampered')
        with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
            backup.verify(self.out)

    def test_invalid_native_is_not_published(self):
        with self.assertRaises((OSError, tarfile.TarError)):
            self.run_create(bad_native=True)
        self.assertFalse(self.out.exists())

    def test_truncated_native_is_rejected_even_with_matching_digest(self):
        self.run_create()
        native = self.out / 'backup.tar.gz'
        native.write_bytes(native.read_bytes()[:-5])
        manifest = json.loads((self.out / 'manifest.json').read_text())
        manifest['files']['backup.tar.gz'] = backup.digest(native)
        (self.out / 'manifest.json').write_text(json.dumps(manifest))
        with self.assertRaises((OSError, EOFError, tarfile.TarError)):
            backup.verify(self.out)

    def test_rejects_running_image_and_network_mismatch(self):
        image_id = self.image_id
        self.image_id = 'sha256:' + '0' * 64
        with patch.object(self.service, 'network_info', return_value={**self.net, 'address': '172.30.0.3'}):
            with self.assertRaisesRegex(ValueError, 'network'):
                backup.runtime_identity(self.service)
        self.image_id = image_id
        original = self.service.run
        def mismatched(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[1:] == ('inspect', 'app'):
                details = json.loads(result)
                details[0]['Image'] = 'sha256:' + 'f' * 64
                return json.dumps(details)
            return result
        with patch.object(self.service, 'run', side_effect=mismatched):
            with self.assertRaisesRegex(ValueError, 'container'):
                backup.runtime_identity(self.service)

    def test_rejects_image_mismatch_and_symlink(self):
        self.run_create()
        m = json.loads((self.out / 'manifest.json').read_text())
        m['image_id'] = 'sha256:' + 'f' * 64
        (self.out / 'manifest.json').write_text(json.dumps(m))
        with self.assertRaisesRegex(ValueError, 'image'):
            backup.verify(self.out)

    def test_oci_layout_and_missing_layer(self):
        data = b'{"architecture":"amd64","os":"linux"}'
        config_name = 'blobs/sha256/' + self.image_id[7:]
        manifest = [{'Config': config_name, 'RepoTags': ['local_discourse/app:latest'],
                     'Layers': ['blobs/sha256/layer']}]
        self.image = archive({config_name: data, 'blobs/sha256/layer': b'layer',
                              'manifest.json': json.dumps(manifest).encode()})
        self.run_create()
        self.assertEqual(backup.verify(self.out), self.image_id)
        missing = archive({config_name: data, 'manifest.json': json.dumps(manifest).encode()})
        (self.out / 'app-image.tar.gz').write_bytes(gzip.compress(missing))
        m = json.loads((self.out / 'manifest.json').read_text())
        m['files']['app-image.tar.gz'] = backup.digest(self.out / 'app-image.tar.gz')
        (self.out / 'manifest.json').write_text(json.dumps(m))
        with self.assertRaisesRegex(ValueError, 'image'):
            backup.verify(self.out)
        (self.out / 'app.yml').unlink()
        (self.out / 'app.yml').symlink_to(self.config)
        with self.assertRaisesRegex(ValueError, 'regular file'):
            backup.verify(self.out)

    def test_restore_holds_mail_and_preserves_recovery_on_success_and_failure(self):
        self.run_create()
        recovery = self.out.parent / 'before-restore'
        calls = []
        def create_saved(path, lock_held=False):
            self.assertTrue(lock_held)
            path.mkdir()
            (path / 'verified').write_text('yes')
        def run(command, **kwargs):
            self.assertTrue(self.hold.exists())
            calls.append(command)
        with patch.object(backup, 'BACKUPS', self.backups), patch.object(backup, 'LOCK', self.lock), \
             patch.object(backup, 'service_module', return_value=self.service), \
             patch.object(backup, 'create', side_effect=create_saved), \
             patch.object(backup.subprocess, 'run', side_effect=run):
            backup.restore(self.out, recovery)
        self.assertEqual(calls[0], ['systemctl', 'restart', 'turnkey-discourse.service'])
        self.assertEqual(calls[1], ['docker', 'exec', 'app', 'discourse', 'enable_restore'])
        self.assertEqual(calls[2][:4], ['docker', 'exec', 'app', 'discourse'])
        self.assertEqual(calls[2][4], 'restore')
        self.assertRegex(calls[2][5], r'^turnkey-restore-[0-9a-f]{32}-v2026-12-0-latest-20261126120000\.tar\.gz$')
        self.assertTrue(self.hold.is_file())
        self.assertTrue((recovery / 'verified').is_file())
        self.assertEqual(list(self.backups.glob('turnkey-restore-*')), [])
        self.hold.unlink()
        recovery2 = self.out.parent / 'before-failure'
        with patch.object(backup, 'BACKUPS', self.backups), patch.object(backup, 'LOCK', self.lock), \
             patch.object(backup, 'service_module', return_value=self.service), \
             patch.object(backup, 'create', side_effect=create_saved), \
             patch.object(backup.subprocess, 'run', side_effect=OSError('fixture failure')):
            with self.assertRaisesRegex(RuntimeError, 'mail remains held'):
                backup.restore(self.out, recovery2)
        self.assertTrue(self.hold.is_file())
        self.assertTrue((recovery2 / 'verified').is_file())

    def test_native_filename_validation_precedes_restore_mutation(self):
        self.run_create()
        manifest_path = self.out / 'manifest.json'
        original = json.loads(manifest_path.read_text())
        self.assertTrue(original['native_filename'].endswith('-v2026-12-0-latest-20261126120000.tar.gz'))
        for invalid in (None, '../escape-v20261126120000.tar.gz',
                        'turnkey-restore-123.tar.gz', 'x-v20261126120000.tar.gz/extra'):
            with self.subTest(filename=invalid):
                manifest = original.copy()
                manifest['native_filename'] = invalid
                manifest_path.write_text(json.dumps(manifest))
                with patch.object(backup, 'LOCK', self.lock), \
                     patch.object(backup, 'service_module', return_value=self.service), \
                     patch.object(backup, 'create') as create:
                    with self.assertRaisesRegex(ValueError, 'Invalid native backup filename'):
                        backup.restore(self.out, self.out.parent / 'recovery')
                    create.assert_not_called()
                    self.assertFalse(self.hold.exists())

    def test_restore_rejects_wrong_image_or_external_smtp_before_changes(self):
        self.run_create()
        config = yaml.safe_load(self.config.read_text())
        config['env']['DISCOURSE_SMTP_ADDRESS'] = 'smtp.example.invalid'
        self.config.write_text(yaml.safe_dump(config))
        with patch.object(backup, 'LOCK', self.lock), patch.object(backup, 'service_module', return_value=self.service), \
             patch.object(backup, 'create') as saved:
            with self.assertRaisesRegex(ValueError, 'managed local SMTP'):
                backup.restore(self.out, self.out.parent / 'before')
            saved.assert_not_called()
        self.assertFalse(self.hold.exists())
        with patch.object(backup, 'LOCK', self.lock), patch.object(backup, 'service_module', return_value=self.service), \
             patch.object(backup, 'verify', return_value='sha256:' + 'f' * 64), patch.object(backup, 'create') as saved:
            with self.assertRaisesRegex(ValueError, 'not compatible'):
                backup.restore(self.out, self.out.parent / 'before')
            saved.assert_not_called()

    def test_participant_failed_apply_rolls_back_synthetic_data(self):
        self.run_create()
        root = self.out.parent
        participant = root / 'participant'
        participant.mkdir(mode=0o700)
        old_native = gzip.compress(archive({'dump.sql.gz': gzip.compress(b'OLD SQL'),
                                            'uploads/default/original/old.png': b'OLD IMAGE'}))
        live = {'payload': old_native}
        restored_names = []
        old_config = self.config.read_bytes()
        old_network = self.state.read_bytes()
        def snapshot(path, lock_held=False):
            self.assertTrue(lock_held)
            shutil.copytree(self.out, path)
            (path / 'backup.tar.gz').write_bytes(old_native)
            manifest = json.loads((path / 'manifest.json').read_text())
            manifest['files']['backup.tar.gz'] = backup.digest(path / 'backup.tar.gz')
            manifest['native_filename'] = 'old-v2026-12-0-latest-20261125120000.tar.gz'
            (path / 'manifest.json').write_text(json.dumps(manifest))
        def run(command, **kwargs):
            if command[:5] == ['docker', 'exec', 'app', 'discourse', 'restore']:
                self.assertTrue(self.hold.is_file())
                restored_names.append(command[5])
                restored = (self.backups / command[5]).read_bytes()
                live['payload'] = restored
                if restored != old_native:
                    raise subprocess.CalledProcessError(1, command)
        with patch.object(backup, 'PARTICIPANT', participant), patch.object(backup, 'BACKUPS', self.backups), \
             patch.object(backup, 'LOCK', self.lock), patch.object(backup, 'service_module', return_value=self.service), \
             patch.object(backup, 'create', side_effect=snapshot), patch.object(backup.subprocess, 'run', side_effect=run), \
             patch.dict(os.environ, {'TKLBAM_ROLLBACK_DIR': str(participant)}):
            with patch.object(sys, 'argv', ['helper', 'participant-prepare', str(self.out)]):
                backup.main()
            self.assertTrue(self.hold.is_file())
            with patch.object(sys, 'argv', ['helper', 'participant-apply', str(self.out)]):
                with self.assertRaises(subprocess.CalledProcessError):
                    backup.main()
            self.assertNotEqual(live['payload'], old_native)
            original = (self.out / 'manifest.json').read_bytes()
            (self.out / 'manifest.json').write_bytes(original + b' ')
            with patch.object(sys, 'argv', ['helper', 'participant-apply', str(self.out)]):
                with self.assertRaisesRegex(ValueError, 'prepared'):
                    backup.main()
            (self.out / 'manifest.json').write_bytes(original)
            self.assertTrue((participant / 'discourse-before' / 'manifest.json').exists())
            with patch.object(sys, 'argv', ['helper', 'participant-rollback']):
                backup.main()
        self.assertEqual(live['payload'], old_native)
        self.assertEqual(len(restored_names), 2)
        self.assertTrue(restored_names[0].endswith('-v2026-12-0-latest-20261126120000.tar.gz'))
        self.assertTrue(restored_names[1].endswith('-v2026-12-0-latest-20261125120000.tar.gz'))
        self.assertTrue(self.hold.is_file())
        self.assertEqual(self.config.read_bytes(), old_config)
        self.assertEqual(self.state.read_bytes(), old_network)

    def test_rollback_before_snapshot_is_a_noop(self):
        participant = self.out.parent / 'participant'
        participant.mkdir(mode=0o700)
        with patch.object(backup, 'PARTICIPANT', participant), patch.object(backup, 'LOCK', self.lock), \
             patch.object(backup, 'service_module', return_value=self.service), \
             patch.object(backup.subprocess, 'run') as execute, \
             patch.dict(os.environ, {'TKLBAM_ROLLBACK_DIR': str(participant)}):
            backup.participant_rollback()
            execute.assert_not_called()
        self.assertFalse(self.hold.exists())

    def test_participant_rejects_noncanonical_state_and_changed_bundle(self):
        self.run_create()
        participant = self.out.parent / 'participant'
        participant.mkdir(mode=0o700)
        with patch.object(backup, 'PARTICIPANT', participant), patch.dict(os.environ, {'TKLBAM_ROLLBACK_DIR': str(participant / '..')}):
            with self.assertRaisesRegex(ValueError, 'participant directory'):
                backup.participant_directory()
        with patch.object(backup, 'PARTICIPANT', participant), patch.dict(os.environ, {'TKLBAM_ROLLBACK_DIR': str(participant)}), \
             patch.object(backup, 'LOCK', self.lock), patch.object(backup, 'service_module', return_value=self.service):
            with self.assertRaises((OSError, ValueError)):
                backup.participant_apply(self.out)
        self.assertFalse(self.hold.exists())

    def test_participant_prepare_rejects_unsafe_native_name_before_mutation(self):
        self.run_create()
        participant = self.out.parent / 'participant'
        participant.mkdir(mode=0o700)
        manifest_path = self.out / 'manifest.json'
        original = json.loads(manifest_path.read_text())
        for name in (None, '../escape-v20261126120000.tar.gz', 'missing-version.tar.gz'):
            manifest = original.copy()
            manifest['native_filename'] = name
            manifest_path.write_text(json.dumps(manifest))
            with self.subTest(name=name), patch.object(backup, 'PARTICIPANT', participant), \
                 patch.object(backup, 'LOCK', self.lock), patch.object(backup, 'service_module', return_value=self.service), \
                 patch.object(backup, 'create') as create, patch.object(backup.subprocess, 'run') as run, \
                 patch.dict(os.environ, {'TKLBAM_ROLLBACK_DIR': str(participant)}):
                with self.assertRaisesRegex(ValueError, 'Invalid native backup filename'):
                    backup.participant_prepare(self.out)
                create.assert_not_called()
                run.assert_not_called()
                self.assertFalse(self.hold.exists())

    def test_enable_mail_keeps_hold_if_configuration_fails(self):
        self.hold.write_text('held')
        with patch.object(backup, 'LOCK', self.lock), patch.object(backup, 'service_module', return_value=self.service), \
             patch.object(self.service, 'configure_postfix', create=True, side_effect=OSError('failure')):
            with self.assertRaises(OSError):
                backup.enable_mail()
        self.assertTrue(self.hold.exists())

    def test_service_start_respects_persistent_mail_hold(self):
        from types import SimpleNamespace
        service_path = Path(__file__).resolve().parents[1] / 'overlay/usr/local/sbin/turnkey-discourse'
        loader = importlib.machinery.SourceFileLoader('discourse_service_for_restore_test', str(service_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        service = importlib.util.module_from_spec(spec)
        loader.exec_module(service)
        def run(*args, **kwargs):
            if args[:3] == ('docker', 'network', 'inspect'):
                return json.dumps([{'Id': 'network-1'}])
            if args[:2] == ('docker', 'inspect'):
                return json.dumps([{'NetworkSettings': {'Networks': {
                    'turnkey-discourse': {'NetworkID': 'network-1', 'IPAddress': self.net['address']}}}}])
            return ''
        self.hold.write_text('held')
        with patch.object(service, 'STATE', self.state), patch.object(service, 'MAIL_HOLD', self.hold), \
             patch.object(service, 'clear_listener'), patch.object(service, 'network_info', return_value=self.net), \
             patch.object(service, 'run', side_effect=run), patch.object(service.subprocess, 'run', return_value=SimpleNamespace(returncode=0)), \
             patch.object(service.os, 'chdir'), patch.object(service, 'configure_postfix') as configure:
            service.start()
            configure.assert_not_called()
            self.hold.unlink()
            service.start()
            configure.assert_called_once()

    def test_existing_destination_is_untouched(self):
        self.out.mkdir()
        (self.out / 'keep').write_text('existing')
        with patch.object(backup, 'service_module', return_value=self.service):
            with self.assertRaisesRegex(ValueError, 'already exists'):
                backup.create(self.out)
        self.assertEqual((self.out / 'keep').read_text(), 'existing')


if __name__ == '__main__':
    unittest.main()
