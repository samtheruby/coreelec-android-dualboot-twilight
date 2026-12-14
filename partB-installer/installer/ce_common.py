#!/usr/bin/env python3
"""CoreELEC-only tools for the v1.3.2 twilight BOX layout. Standard library only.
Geometry and boot gate derived from the supplied v1.3.2 installer. No installer imports.
"""
import argparse
import base64
import contextlib
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import struct
import subprocess as sp
import tempfile
import time
import zlib

VERSION = '0.2.0-candidate'
DISK = '/dev/block/mmcblk0'
TOTAL = 61071360
MODEL = 'MiTV-AFMU0'
CHUNK = 1024 * 1024
# Exact source v1.3.2 box geometry; tuple = (GPT entry, first, last LBA).
GEOMETRY = {'userdata': (32,6713344,37023743), 'CE_FLASH': (33,37023744,40095743),
            'CE_STORAGE': (34,40095744,61067263), 'boot_a': (21,997376,1128447),
            'boot_b': (22,1130496,1261567), 'dtbo_a': (12,704512,708607),
            'dtbo_b': (13,710656,714751), 'env': (2,221184,237567),
            'misc': (11,698368,702463), 'reserved': (1,73728,204799)}
DOVI = 'f6c26659a255447685ceac9441e399c999b1fae9c6435c48d70e14a14dd7f8f7'
HOOK = 'ec59d670ec669904823c1ef620664b81dc60f1c4adba4c52949c311eb2c8c972'
EXTRAS = ('android_bt_config.conf', 'android_macs.conf')
ANDROID_CMD = ('if test ${bootfromnand} = 1; then setenv bootfromnand 0; saveenv; '
               'else run bootfromsd; run bootfromusb; '
               'if test ${boot_ce} = 1; then setenv boot_ce 0; saveenv; '
               'run bootcefromemmc; fi; fi; run storeboot')
CE_CMD = ('if test ${bootfromnand} = 1; then setenv bootfromnand 0; saveenv; '
          'else run bootfromsd; run bootfromusb; run bootcefromemmc; fi; run storeboot')

class Refuse(Exception): pass

def require(ok, msg):
    if not ok: raise Refuse(msg)

def sha(data): return hashlib.sha256(data).hexdigest()
def hexhash(s): return isinstance(s,str) and re.fullmatch(r'[0-9a-f]{64}',s) is not None

def rawopen(path):
    return gzip.open(path,'rb') if str(path).endswith('.gz') else open(path,'rb')

def digest(path, raw=False, limit=None):
    h=hashlib.sha256(); n=0
    with (rawopen(path) if raw else open(path,'rb')) as f:
        while b := f.read(CHUNK):
            n+=len(b)
            require(limit is None or n<=limit, f'{path.name}: expands beyond expected size')
            h.update(b)
    return n,h.hexdigest()

def expect_file(path, size, h, raw=True):
    require(path.is_file() and not path.is_symlink(), f'Missing/nonregular file: {path}')
    require(type(size) is int and size>0 and hexhash(h), f'Invalid manifest entry for {path.name}')
    require(digest(path,raw, size if raw else None)==(size,h), f'Size/SHA-256 mismatch: {path.name}')

def load_json(path):
    def pairs(xs):
        d={}
        for k,v in xs:
            require(k not in d, f'Duplicate JSON key: {k}'); d[k]=v
        return d
    return json.loads(path.read_text(),object_pairs_hook=pairs)

def save_json(path, data):
    tmp=path.with_name(path.name+'.partial')
    require(not path.exists(),'Manifest already exists')
    with tmp.open('x') as f:
        json.dump(data,f,indent=2); f.write('\n'); f.flush(); os.fsync(f.fileno())
    os.replace(tmp,path)

def size_of(name):
    _,a,b=GEOMETRY[name]; return (b-a+1)*512

def targets(slot):
    require(slot in ('_a','_b'),'Invalid CoreELEC slot')
    return ('CE_FLASH','CE_STORAGE','boot'+slot,'dtbo'+slot)

def crc(b): return zlib.crc32(b)&0xffffffff

def parse_gpt(header, arr, current, other, arr_lba):
    require(len(header)==512 and header[:8]==b'EFI PART','GPT signature invalid')
    rev,sz,stored=struct.unpack_from('<III',header,8)
    require(rev==0x10000 and 92<=sz<=512,'GPT header format invalid')
    h=bytearray(header[:sz]); struct.pack_into('<I',h,16,0)
    require(crc(h)==stored,'GPT header CRC invalid')
    me,alt,first,last=struct.unpack_from('<QQQQ',header,24)
    pe,num,esize,ac=struct.unpack_from('<QIII',header,72)
    require((me,alt,pe,num,esize)==(current,other,arr_lba,128,128),'Unexpected GPT geometry')
    require((first,last)==(34,TOTAL-34),'Unexpected usable GPT region')
    require(len(arr)==16384 and crc(arr)==ac,'GPT entry CRC invalid')
    parts={}; ranges=[]
    for i in range(num):
        e=arr[i*128:(i+1)*128]
        if not any(e[:16]): continue
        name=e[56:].decode('utf-16-le').split('\0')[0]
        a,b=struct.unpack_from('<QQ',e,32)
        require(name and name not in parts and first<=a<=b<=last,'Invalid/duplicate GPT partition')
        parts[name]=(i+1,a,b); ranges.append((a,b,name))
    ranges.sort()
    require(all(a[1]<b[0] for a,b in zip(ranges,ranges[1:])), 'Overlapping GPT partitions')
    for name,g in GEOMETRY.items(): require(parts.get(name)==g, f'Unexpected GPT geometry: {name}')
    return header[56:72],parts

def parse_env(b):
    require(len(b)==65536 and struct.unpack_from('<I',b)[0]==crc(b[4:]),'U-Boot environment CRC invalid')
    d={}
    for item in b[4:].split(b'\0'):
        if not item: break
        k,sep,v=item.partition(b'='); require(sep and k not in d,'Malformed environment')
        d[k]=v
    return d

def recovery_env(b):
    d=parse_env(b); d[b'boot_ce']=b'1'
    data=b'\0'.join(k+b'='+v for k,v in d.items())+b'\0\0'
    require(len(data)<=65532,'Environment too large'); data=data.ljust(65532,b'\0')
    return struct.pack('<I',crc(data))+data

class Device:
    def __init__(self,serial=None):
        require(shutil.which('adb') is not None,'adb not on PATH')
        r=sp.run(['adb','devices'],capture_output=True,check=True,text=True)
        found=[x.split()[0] for x in r.stdout.splitlines()[1:] if len(x.split())==2 and x.split()[1]=='device']
        if serial is None:
            require(len(found)==1,'Connect exactly one authorized Android device or use --serial'); serial=found[0]
        require(serial in found,'Selected device not connected/authorized')
        self.serial=serial; self.su=None; self.state=None
        for candidate in ('/debug_ramdisk/su','su'):
            self.su=candidate
            r=self.run('id',check=False)
            if r.returncode==0 and re.search(rb'\buid=0\(',r.stdout): break
        else: raise Refuse('Magisk root unavailable')
        require(self.run('exit 37',check=False).returncode==37,'ADB/root exit status not reliable')
        probe=bytes(range(256))*16
        require(self.run('cat',data=probe).stdout==probe,'ADB/root binary stdin/stdout test failed')
        require(self.run('set -o pipefail; true | true',check=False).returncode==0 and self.run('set -o pipefail; false | true',check=False).returncode==1,'Root shell pipefail unavailable')
        print(f'ADB {serial}; root {self.su}; binary transport verified',flush=True)

    def args(self,cmd): return ['adb','-s',self.serial,'shell','-T',self.su+' -c '+shlex.quote(cmd)]
    def run(self,cmd,data=None,check=True,timeout=90):
        r=sp.run(self.args(cmd),input=data if data is not None else b'',capture_output=True,timeout=timeout)
        if check: require(r.returncode==0, f'Device command failed ({r.returncode}): {r.stderr.decode(errors="replace")[:300]}')
        return r
    def text(self,cmd): return self.run(cmd).stdout.decode().strip()
    def prop(self,key): return self.text('getprop '+key)
    def diskread(self,lba,sectors):
        b=self.run(f'dd if={DISK} bs=512 skip={lba} count={sectors} 2>/dev/null').stdout
        require(len(b)==sectors*512,'Short GPT read'); return b
    def node(self,name):
        require(name in GEOMETRY,'Partition not allowlisted')
        return '/dev/block/mmcblk0p'+str(GEOMETRY[name][0])
    def nodecheck(self,name):
        idx,start,end=GEOMETRY[name]; node=self.node(name); sys='/sys/class/block/mmcblk0p'+str(idx)
        out=self.text(f'test -b {node} && readlink -f /dev/block/by-name/{name} && cat {sys}/start {sys}/size {sys}/dev && blockdev --getsize64 {node}')
        fields=out.splitlines(); require(len(fields)==5 and fields[0]==node, f'Bad by-name node: {name}: {fields}')
        require(fields[1:3]==[str(start),str(end-start+1)] and fields[4]==str(size_of(name)),'Kernel geometry mismatch: '+name)
        require(re.fullmatch(r'\d+:\d+',fields[3]),'Invalid block major:minor')
        return fields[3]
    def read_small(self,name,n):
        require(0<n<=size_of(name) and n%512==0,'Invalid small read')
        b=self.run(f'dd if={self.node(name)} bs=512 count={n//512} 2>/dev/null').stdout
        require(len(b)==n,'Short read: '+name); return b
    def quiet(self,parts):
        ids={self.nodecheck(n):n for n in parts}
        # Inspect one representative per mount namespace; fail if an extant process is inaccessible.
        cmd='''set -e
seen=' '
for p in /proc/[0-9]*; do
  ns=$(readlink "$p/ns/mnt" 2>/dev/null) || { [ ! -d "$p" ] && continue; [ ! -e "$p/ns/mnt" ] && continue; exit 31; }
  case "$seen" in *" $ns "*) continue;; esac
  if cat "$p/mountinfo" 2>/dev/null; then seen="$seen$ns "; else [ ! -d "$p" ] || exit 32; fi
done
cat /proc/self/mountinfo
'''
        mounts=self.text(cmd)
        for line in mounts.splitlines():
            fields=line.split()
            require(len(fields)>=6,'Unreadable mountinfo')
            require(fields[2] not in ids, 'Target mounted: '+ids.get(fields[2],'?')+' at '+fields[4])
        swaps=self.text('cat /proc/swaps')
        for n in parts:
            require(n not in swaps and self.node(n) not in swaps,'Target in swap use')
            sys='/sys/class/block/'+self.node(n).split('/')[-1]
            require(self.text(f'ls -A {sys}/holders')=='','Target has block holders: '+n)
        # Module runs once after Android boot. Refuse while exporter still active.
        ps=self.text('ps -A -o ARGS')
        require(not any('toolbox_export/service.sh' in x for x in ps.splitlines()),'Bluetooth export still running; wait until it finishes')
    def preflight(self,android_default=True):
        require(self.prop('ro.product.model')==MODEL and self.prop('ro.product.device')=='twilight' and self.prop('ro.product.name')=='twilight','Wrong device; BOX only')
        hw=self.prop('ro.serialno'); require(bool(hw) and hw!='unknown','Missing hardware serial')
        require(self.prop('sys.boot_completed')=='1','Android has not finished booting')
        require(self.prop('ro.boot.verifiedbootstate')=='orange','Expected unlocked bootloader (orange)')
        require(self.text('cat /sys/class/block/mmcblk0/size')==str(TOTAL),'Unexpected eMMC size')
        require(self.text('blockdev --getss '+DISK)=='512','Unexpected logical sector size')
        active=self.prop('ro.boot.slot_suffix'); require(active in ('_a','_b'),'Unknown Android slot')
        slot='_b' if active=='_a' else '_a'; parts=targets(slot)
        p=self.diskread(0,34); b=self.diskread(TOTAL-33,33)
        g1,t1=parse_gpt(p[512:1024],p[1024:],1,TOTAL-1,2)
        g2,t2=parse_gpt(b[-512:],b[:-512],TOTAL-1,1,TOTAL-33)
        require(g1==g2 and t1==t2 and p[1024:]==b[:-512],'Primary/backup GPT differ')
        for n in (*parts,'userdata','env','misc','reserved'): self.nodecheck(n)
        env=self.read_small('env',65536); d=parse_env(env)
        gate=d.get(b'bootcefromemmc',b'').decode('latin1')
        require(f'imgread kernel boot{slot} ' in gate and f' {"dtbo"+slot} 0 0x20000' in gate and 'boot=LABEL=CE_FLASH disk=LABEL=CE_STORAGE' in gate,'Live boot gate points to wrong slot')
        bootcmd=d.get(b'bootcmd',b'').decode('latin1')
        require(bootcmd in (ANDROID_CMD,CE_CMD),'Unknown boot gate; refuses to guess')
        default='android' if bootcmd==ANDROID_CMD else 'coreelec'
        require(not android_default or default=='android','Set Android as default and normally reboot into Android first')
        require(d.get(b'boot_ce')==b'0' and d.get(b'bootfromnand')==b'0','A one-shot boot flag is active; clear by normal Android reboot')
        misc=self.read_small('misc',2560); m=misc[2048:2080]
        require(m[4:8]==b'BCAB' and struct.unpack_from('<I',m,28)[0]==crc(m[:28]),'Invalid Android A/B metadata')
        ai=12 if active=='_a' else 14; ci=14 if ai==12 else 12
        require(m[ci]==0 and m[ai]&0x0f and m[ai]&0x80,'CE slot not disabled or Android slot not marked successful')
        require(misc[:32].split(b'\0')[0] in (b'',), 'Nonempty bootloader recovery command; inspect before proceeding')
        require(self.read_small('reserved',512)[:4]!=b'MPT\0','Stock MPT is present; refusing')
        fs=self.text("stat -f -c '%b %S' /data").split()
        require(len(fs)==2 and all(x.isdigit() for x in fs) and 0<int(fs[0])*int(fs[1])<=size_of('userdata'),'Android /data filesystem is oversized/unreadable')
        self.quiet(parts)
        state={'model':MODEL,'hardware_serial':hw,'active_slot':active,'ce_slot':slot,'disk_guid':g1.hex(),'gpt_sha256':sha(p+b),'boot_default':default}
        self.state=state; self.env=env; self.misc=misc; self.gpt=(p,b)
        print(f'GPT/geometry OK; Android {active}; CE {slot}; default {default}; all targets unmounted',flush=True)
        return state
    def guard(self,baseline):
        env,misc=self.env,self.misc
        require(self.preflight()==baseline and self.env==env and self.misc==misc,'Device state changed during operation')
    def read_cmd(self,name,n):
        require(name in targets(self.state['ce_slot']) and 0<n<=size_of(name) and n%512==0,'Invalid CE read')
        node=self.node(name)
        if n==size_of(name): return 'cat '+node
        bs=math.gcd(n,CHUNK); return f'dd if={node} bs={bs} count={n//bs} 2>/dev/null'
    def device_hash(self,name,n):
        out=self.text('set -o pipefail; '+self.read_cmd(name,n)+' | sha256sum') if n<CHUNK else self.run('set -o pipefail; '+self.read_cmd(name,n)+' | sha256sum',timeout=3600).stdout.decode().strip()
        h=out.split()[0] if out else ''; require(hexhash(h),'Bad device hash: '+name); return h
    def backup(self,name,path):
        n=size_of(name); h=hashlib.sha256(); total=0; report=0
        with tempfile.TemporaryFile() as err:
            p=sp.Popen(self.args(self.read_cmd(name,n)),stdin=sp.DEVNULL,stdout=sp.PIPE,stderr=err)
            try:
                with path.open('xb') as f:
                    with gzip.GzipFile(fileobj=f,mode='wb',compresslevel=1,mtime=0) as gz:
                        while b:=p.stdout.read(CHUNK):
                            total+=len(b); require(total<=n,'Backup read exceeded partition'); h.update(b); gz.write(b)
                            report=progress(name,total,n,report)
                    f.flush(); os.fsync(f.fileno())
                require(p.wait()==0 and total==n,'Incomplete partition backup: '+name)
            finally:
                if p.poll() is None: p.kill(); p.wait()
                p.stdout.close()
        require(self.device_hash(name,n)==h.hexdigest(),'Device changed during backup: '+name)
        expect_file(path,n,h.hexdigest())
        return {'raw_bytes':n,'raw_sha256':h.hexdigest(),'file_sha256':digest(path)[1]}
    def write(self,name,path,n,h):
        require(name in targets(self.state['ce_slot']) and 0<n<=size_of(name) and n%512==0,'Write target/size refused')
        self.quiet(targets(self.state['ce_slot']))
        node=self.node(name); cap=size_of(name)
        cmd=f'set -e; test "$(blockdev --getsize64 {node})" = {cap}; dd of={node} bs=1048576 conv=fsync; sync; blockdev --flushbufs {node}'
        total=0; report=0; hh=hashlib.sha256()
        print('Writing '+name,flush=True)
        with tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as out:
            p=sp.Popen(self.args(cmd),stdin=sp.PIPE,stdout=out,stderr=err)
            try:
                with rawopen(path) as f:
                    while b:=f.read(CHUNK):
                        total+=len(b); require(total<=n,'Source expanded beyond declared size'); hh.update(b); p.stdin.write(b)
                        report=progress(name,total,n,report)
                p.stdin.close(); require(p.wait(timeout=1800)==0,'Device write/flush failed: '+name)
                require(total==n and hh.hexdigest()==h,'Source changed during write: '+name)
            finally:
                if p.poll() is None: p.kill(); p.wait()
                with contextlib.suppress(BrokenPipeError): p.stdin.close()
        require(self.device_hash(name,n)==h,'Read-back SHA-256 mismatch: '+name)
        print('Verified '+name,flush=True)
    def flash_mount(self,body,rw=False,data=None):
        self.quiet(targets(self.state['ce_slot']))
        # Private, unique path; only CE_FLASH may be mounted by this helper.
        m='/mnt/ce-tools-'+os.urandom(8).hex(); node=self.node('CE_FLASH'); ident=self.nodecheck('CE_FLASH')
        mode='rw' if rw else 'ro'
        script=(f'set -e; mkdir {m}; trap \'umount {m} 2>/dev/null || true; rmdir {m} 2>/dev/null || true\' EXIT; '
                f'mount -t vfat -o {mode} {node} {m}; '
                f'awk \'$3=="{ident}" && $5=="{m}" {{ok=1}} END {{exit !ok}}\' /proc/self/mountinfo; '
                +body.replace('@M@',m)+'; '+('sync; ' if rw else '')+f'umount {m}; rmdir {m}; trap - EXIT')
        result=self.run(script,data=data,timeout=600).stdout
        self.quiet(targets(self.state['ce_slot']))
        return result
    def flash_extras(self):
        body='; '.join(f'if [ -f @M@/{n} ]; then printf "{n} "; base64 @M@/{n} | tr -d "\\n"; printf "\\n"; fi' for n in EXTRAS)
        out=self.flash_mount('set -o pipefail; '+body).decode(); extras={}
        for line in out.splitlines():
            name,sep,b64=line.partition(' '); require(sep and name in EXTRAS and name not in extras,'Invalid export file')
            data=base64.b64decode(b64,validate=True); require(len(data)<=1024*1024,'Unexpectedly large export'); extras[name]=data
        return extras
    def deploy(self,files,expected):
        # Check the cloud image's kernel, DTB, hook and Dolby module before changing FAT.
        names=('kernel.img','user-update.sh','dovi.ko','SYSTEM')
        body='; '.join(f'sha256sum @M@/{n}' for n in names)
        body+='; md5sum @M@/SYSTEM; cat @M@/SYSTEM.md5; md5sum @M@/kernel.img; cat @M@/kernel.img.md5'
        lines=self.flash_mount(body).decode().splitlines(); require(len(lines)==8,'Missing/invalid system checksums')
        require(lines[0].split()[0]==expected['kernel'] and lines[1].split()[0]==HOOK and lines[2].split()[0]==DOVI,'Kernel/hook/Dolby module mismatch')
        require(lines[4].split()[0]==lines[5].split()[0] and lines[6].split()[0]==lines[7].split()[0],'CoreELEC internal MD5 mismatch')
        dtb=self.flash_mount('cat @M@/dtb.img'); require(0<len(dtb)<=131072 and dtb[:4]==b'\xd0\x0d\xfe\xed' and sha(dtb.ljust(131072,b'\0'))==expected['dtb'],'DTB mismatch')
        for n,data in files.items():
            require(n in (*EXTRAS,'ce_slot.conf','env_dualboot.bin'),'Unexpected FAT file')
            self.flash_mount(f'cat > @M@/{n}',rw=True,data=data)
        # Remount read-only and independently verify files after FAT modifications.
        for n,data in files.items():
            require(self.flash_mount(f'cat @M@/{n}')==data,'FAT recovery file verification failed: '+n)
        final=self.flash_mount('; '.join(f'sha256sum @M@/{n}' for n in names)).decode().splitlines()
        require([x.split()[0] for x in final]==[x.split()[0] for x in lines[:4]],'Final CE_FLASH system files changed')
        print('Recovery files and preserved Android exports verified',flush=True)

def progress(label,n,total,last):
    if n==total or n-last>=256*CHUNK:
        print(f'  {label}: {n//CHUNK:,}/{total//CHUNK:,} MiB',flush=True); return n
    return last

def identity(state): return {k:state[k] for k in ('model','hardware_serial','active_slot','ce_slot','disk_guid','gpt_sha256')}

def verify_backup(folder,state):
    meta=load_json(folder/'backup-manifest.json')
    require(meta.get('format')==1 and meta.get('identity')==identity(state),'Backup belongs to a different device/layout/slot')
    entries=meta.get('partitions',{}); require(set(entries)==set(targets(state['ce_slot'])),'Incomplete backup')
    diag=meta.get('diagnostics',{}); require(set(diag)=={'env.bin','misc-first2560.bin','gpt-primary.bin','gpt-backup.bin'},'Incomplete backup diagnostics')
    for name,h in diag.items():
        p=folder/name; require(p.is_file() and not p.is_symlink() and hexhash(h) and digest(p)[1]==h,'Diagnostic backup mismatch: '+name)
    for n,e in entries.items():
        p=folder/(n+'.img.gz'); require(e['raw_bytes']==size_of(n) and hexhash(e['file_sha256']),'Invalid backup manifest: '+n)
        print('Validating backup '+n,flush=True)
        require(digest(p)[1]==e['file_sha256'],'Compressed backup hash mismatch: '+n)
        expect_file(p,e['raw_bytes'],e['raw_sha256'])
    return entries

def verify_images(folder,slot):
    files={'CE_FLASH':'ce_flash.img.gz','CE_STORAGE':'ce_storage.img.gz','boot'+slot:'boota.img','dtbo'+slot:'dtboa.img'}
    expected=set(files.values())|{'CE_BUILD.json','image-manifest.json'}; sums={}
    for line in (folder/'SHA256SUMS.txt').read_text().splitlines():
        fields=line.split(); require(len(fields)==2,'Malformed SHA256SUMS'); h,n=fields; n=n.lstrip('*')
        require(n in expected and n not in sums and hexhash(h),'Unexpected/duplicate checksum entry'); sums[n]=h
    require(set(sums)==expected,'Missing checksums')
    for n,h in sums.items():
        p=folder/n; require(p.is_file() and not p.is_symlink() and digest(p)[1]==h,'Package SHA-256 mismatch: '+n)
    manifest=load_json(folder/'image-manifest.json'); build=load_json(folder/'CE_BUILD.json')
    require(manifest.get('device')=='box' and manifest.get('model')==MODEL and re.fullmatch(r'[0-9a-f]{40}',manifest.get('source_commit','')),'Wrong cloud manifest')
    require(build.get('source')=='nightly' and re.fullmatch(r'CoreELEC-Amlogic-no\.aarch64-22\.0-Piers_nightly_\d{8}',build.get('build','')),'Unexpected nightly provenance')
    require(set(manifest.get('images',{}))==set(files.values()),'Wrong manifest image list')
    result={}
    for name,filename in files.items():
        e=manifest['images'][filename]; n=e['raw_bytes']; h=e['raw_sha256']; p=folder/filename
        require(type(n) is int and n%512==0 and 0<n<=size_of(name),'Image size invalid: '+filename)
        if name.startswith('CE_'): require(n==size_of(name),'Wrong filesystem size')
        if name.startswith('dtbo'): require(n==131072,'Wrong DTB image size'); require(p.open('rb').read(4)==b'\xd0\x0d\xfe\xed','Wrong DTB magic')
        print('Validating raw '+filename,flush=True); expect_file(p,n,h)
        result[name]=(p,n,h)
    print('Package verified: '+build['build'],flush=True)
    return result

def base_parser(description):
    p=argparse.ArgumentParser(description=description); p.add_argument('--serial'); return p

def finish(main):
    try: main()
    except (Refuse,OSError,ValueError,KeyError,TypeError,sp.SubprocessError,EOFError,KeyboardInterrupt) as e:
        print(f'\nSTOP: {e or type(e).__name__}. No automatic reboot. If writes started, do not boot CoreELEC; keep Android running and retain backup.',flush=True)
        raise SystemExit(1)
