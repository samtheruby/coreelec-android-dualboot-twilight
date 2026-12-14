#!/usr/bin/env python3
"""Read-only on Android: verified full CoreELEC partition backup to Mac."""
from ce_common import *

def main():
    p=base_parser(__doc__); p.add_argument('--output',type=Path,help='New backup directory (must not exist)'); p.add_argument('--dry-run',action='store_true'); a=p.parse_args()
    os.umask(0o077)
    d=Device(a.serial); state=d.preflight(android_default=False); parts=targets(state['ce_slot'])
    folder=(a.output or Path.home()/'Downloads'/'coreelec-backups'/time.strftime('%Y%m%d-%H%M%S')).expanduser().resolve()
    need=sum(size_of(n) for n in parts)+256*CHUNK
    print(f'Backup destination: {folder}\nWorst-case free space required: {need/1024**3:.2f} GiB',flush=True)
    for n in parts: print(f'  {n}: {size_of(n):,} bytes')
    if a.dry_run:
        print('DRY RUN: no partition backup or device writes.'); return
    require(not folder.exists(),'Backup directory already exists; choose a NEW directory')
    folder.parent.mkdir(parents=True,exist_ok=True)
    require(shutil.disk_usage(folder.parent).free>=need,'Insufficient Mac disk space for worst-case backup')
    folder.mkdir(mode=0o700)
    # The manifest is the completion marker. Partial backups cannot be used for restore.
    diag={'env.bin':d.env,'misc-first2560.bin':d.misc,'gpt-primary.bin':d.gpt[0],'gpt-backup.bin':d.gpt[1]}
    for name,b in diag.items():
        with (folder/name).open('xb') as f: f.write(b); f.flush(); os.fsync(f.fileno())
    entries={}
    try:
        for n in parts:
            # Read-only backup supports either boot default; preserve original state.
            old_env,old_misc=d.env,d.misc
            require(d.preflight(android_default=False)==state and d.env==old_env and d.misc==old_misc,'Device changed during backup')
            print('Backing up '+n,flush=True); entries[n]=d.backup(n,folder/(n+'.img.gz'))
        old_env,old_misc=d.env,d.misc
        require(d.preflight(android_default=False)==state and d.env==old_env and d.misc==old_misc,'Device changed during backup')
        for n,e in entries.items():
            require(d.device_hash(n,e['raw_bytes'])==e['raw_sha256'],'Partition changed after backup: '+n)
        save_json(folder/'backup-manifest.json',{'format':1,'tool_version':VERSION,'identity':identity(state),'boot_default_at_backup':state['boot_default'],'partitions':entries,'diagnostics':{n:sha(b) for n,b in diag.items()}})
    except BaseException:
        print('Incomplete backup retained at '+str(folder)+'; no valid completion manifest.',flush=True); raise
    print('\nFULL BACKUP VERIFIED: '+str(folder)+'\nKeep this directory private. Android was not flashed.',flush=True)

if __name__=='__main__': finish(main)
