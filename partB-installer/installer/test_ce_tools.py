import gzip, json, struct, tempfile, unittest, shlex
from pathlib import Path
from unittest.mock import patch, MagicMock
import ce_common as c
import reflash_ce,restore_ce

class Tests(unittest.TestCase):
    def gpt(self):
        arr=bytearray(16384)
        for n,(i,a,b) in c.GEOMETRY.items():
            e=bytearray(128); e[0]=1; e[16]=i; struct.pack_into('<QQ',e,32,a,b); e[56:56+len(n)*2]=n.encode('utf-16-le'); arr[(i-1)*128:i*128]=e
        def header(a):
            h=bytearray(512); h[:8]=b'EFI PART'; struct.pack_into('<II',h,8,0x10000,92); struct.pack_into('<QQQQ',h,24,1,c.TOTAL-1,34,c.TOTAL-34); h[56:72]=b'A'*16; struct.pack_into('<QIII',h,72,2,128,128,c.crc(a)); struct.pack_into('<I',h,16,c.crc(h[:92])); return bytes(h)
        return header,arr
    def test_gpt_good(self):
        h,a=self.gpt(); self.assertEqual(c.parse_gpt(h(a),a,1,c.TOTAL-1,2)[1],c.GEOMETRY)
    def test_gpt_crc(self):
        h,a=self.gpt(); old=h(a); a[0]^=1
        with self.assertRaises(c.Refuse): c.parse_gpt(old,a,1,c.TOTAL-1,2)
    def test_gpt_wrong_geometry_even_valid_crc(self):
        h,a=self.gpt(); struct.pack_into('<Q',a,(33-1)*128+32,37023745)
        with self.assertRaises(c.Refuse): c.parse_gpt(h(a),a,1,c.TOTAL-1,2)
    def test_gpt_overlap(self):
        h,a=self.gpt(); e=bytearray(128); e[0]=1; struct.pack_into('<QQ',e,32,37023744,37023744); e[56:64]='evil'.encode('utf-16-le'); a[34*128:35*128]=e
        with self.assertRaises(c.Refuse): c.parse_gpt(h(a),a,1,c.TOTAL-1,2)
    def test_env_recovery_only_boot_flag(self):
        b=b'boot_ce=0\0bootcmd=abc\0identity=xyz\0\0'.ljust(65532,b'\0'); raw=struct.pack('<I',c.crc(b))+b
        self.assertEqual(c.parse_env(c.recovery_env(raw)),{b'boot_ce':b'1',b'bootcmd':b'abc',b'identity':b'xyz'}); self.assertEqual(c.parse_env(raw)[b'boot_ce'],b'0')
    def test_env_crc(self):
        with self.assertRaises(c.Refuse): c.parse_env(bytes(65536))
    def test_raw_hash_and_limit(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'test.gz'; p.write_bytes(gzip.compress(b'hello'))
            c.expect_file(p,5,c.sha(b'hello'))
            with self.assertRaises(c.Refuse): c.expect_file(p,4,c.sha(b'hello'))
            with self.assertRaises(c.Refuse): c.expect_file(p,5,c.sha(b'other'))
    def test_backup_manifest_wrong_device(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td); (p/'backup-manifest.json').write_text(json.dumps({'format':1,'identity':{}}))
            state=dict(model='box',hardware_serial='test',active_slot='_a',ce_slot='_b',disk_guid='x',gpt_sha256='y')
            with self.assertRaises(c.Refuse): c.verify_backup(p,state)
    def test_no_backup_no_flash(self):
        with patch('sys.argv',['reflash_ce.py','--images','x','--yes']),patch.object(reflash_ce,'Device') as dev:
            with self.assertRaises(c.Refuse): reflash_ce.main()
            dev.assert_not_called()
    def test_reflash_dry_run_no_mount_or_write(self):
        state={'ce_slot':'_b'}; d=MagicMock(); d.preflight.return_value=state
        with patch('sys.argv',['reflash_ce.py','--images','x']),patch.object(reflash_ce,'Device',return_value=d),patch.object(reflash_ce,'verify_images',return_value={}):
            reflash_ce.main(); d.write.assert_not_called(); d.flash_extras.assert_not_called(); d.deploy.assert_not_called()
    def test_restore_dry_run_no_write(self):
        state={'ce_slot':'_b'}; d=MagicMock(); d.preflight.return_value=state
        with patch('sys.argv',['restore_ce.py','--backup','x']),patch.object(restore_ce,'Device',return_value=d),patch.object(restore_ce,'verify_backup',return_value={}):
            restore_ce.main(); d.write.assert_not_called()
    def test_stale_backup_refused(self):
        state={'ce_slot':'_b'}; d=MagicMock(); d.preflight.return_value=state; d.device_hash.return_value='wrong'
        e={'CE_FLASH':{'raw_bytes':512,'raw_sha256':'good'}}
        with patch('sys.argv',['reflash_ce.py','--images','x','--backup','b','--yes']),patch.object(reflash_ce,'Device',return_value=d),patch.object(reflash_ce,'verify_images',return_value={}),patch.object(reflash_ce,'verify_backup',return_value=e):
            with self.assertRaises(c.Refuse): reflash_ce.main()
            d.write.assert_not_called(); d.flash_extras.assert_not_called()
    def test_targets(self):
        self.assertEqual(c.targets('_b'),('CE_FLASH','CE_STORAGE','boot_b','dtbo_b'))
        self.assertEqual(c.size_of('CE_FLASH'),1572864000); self.assertEqual(c.size_of('CE_STORAGE'),10737418240)
        self.assertEqual(c.size_of('boot_b'),67108864); self.assertEqual(c.size_of('dtbo_b'),2097152)
    def test_stream_backup_and_restore_simulated(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); part=root/'partition'; image=root/'backup.gz'; data=bytes(range(256))*16; part.write_bytes(data)
            d=object.__new__(c.Device); d.state={'ce_slot':'_b'}; d.node=lambda n:str(part); d.quiet=lambda parts:None
            def args(cmd):
                if 'dd of=' in cmd: return ['sh','-c','cat > '+shlex.quote(str(part))]
                return ['sh','-c',cmd]
            d.args=args
            with patch.object(c,'size_of',return_value=len(data)):
                e=d.backup('CE_FLASH',image); self.assertEqual(e['raw_sha256'],c.sha(data)); self.assertEqual(gzip.decompress(image.read_bytes()),data)
                part.write_bytes(b'X'*len(data)); d.write('CE_FLASH',image,e['raw_bytes'],e['raw_sha256']); self.assertEqual(part.read_bytes(),data)
    def test_write_refuses_android_partition(self):
        d=object.__new__(c.Device); d.state={'ce_slot':'_b'}
        with self.assertRaises(c.Refuse): d.write('boot_a',Path('x'),512,'x')
        with self.assertRaises(c.Refuse): d.write('CE_FLASH',Path('x'),c.size_of('CE_FLASH')+512,'x')
if __name__=='__main__': unittest.main()
