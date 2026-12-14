#!/usr/bin/env python3
"""Replace CoreELEC only. A complete matching backup is mandatory for real writes."""
from ce_common import *

def main():
    p=base_parser(__doc__); p.add_argument('--images',required=True,type=Path); p.add_argument('--backup',type=Path); p.add_argument('--os-only',action='store_true',help='Preserve CE_STORAGE (Kodi settings/add-ons)'); m=p.add_mutually_exclusive_group(); m.add_argument('--yes',action='store_true'); m.add_argument('--dry-run',action='store_true'); a=p.parse_args()
    require(not a.yes or a.backup is not None,'--yes requires --backup pointing to a complete verified backup')
    d=Device(a.serial); state=d.preflight(); slot=state['ce_slot']; imgs=verify_images(a.images.expanduser().resolve(),slot)
    entries=verify_backup(a.backup.expanduser().resolve(),state) if a.backup else None
    if entries:
        for n,e in entries.items():
            print('Checking live partition against backup: '+n,flush=True)
            require(d.device_hash(n,e['raw_bytes'])==e['raw_sha256'],'Backup is stale: '+n+'. Take a new backup before reflashing.')
    order=tuple(n for n in ('CE_STORAGE','CE_FLASH','dtbo'+slot,'boot'+slot) if not (a.os_only and n=='CE_STORAGE'))
    print('Reflash plan: '+', '.join(order)+('; CE_STORAGE preserved' if a.os_only else '; CE_STORAGE ERASED'))
    print('Will regenerate update-recovery files on CE_FLASH, retain available Android BT/MAC exports, and verify pinned hook/Dolby module.')
    if not a.yes:
        print('DRY RUN: no device mounts or writes. '+('Backup verified.' if entries else 'Real write requires a verified matching --backup.')); return
    d.guard(state)
    extras=d.flash_extras(); files={**extras,'ce_slot.conf':('CE_SLOT='+slot[-1]+'\n').encode(),'env_dualboot.bin':recovery_env(d.env)}
    d.guard(state)
    for n in order:
        d.guard(state); path,size,h=imgs[n]; d.write(n,path,size,h)
    d.guard(state)
    # CE_FLASH raw hash was checked BEFORE changing its FAT contents.
    d.deploy(files,{'kernel':imgs['boot'+slot][2],'dtb':imgs['dtbo'+slot][2]})
    d.guard(state)
    for n in ('CE_STORAGE','dtbo'+slot,'boot'+slot):
        if a.os_only and n=='CE_STORAGE': size,h=entries[n]['raw_bytes'],entries[n]['raw_sha256']
        else: _,size,h=imgs[n]
        require(d.device_hash(n,size)==h,'Final read-back mismatch: '+n)
    print('REFLASH VERIFIED. No automatic reboot. Android remains the default.')
    if not a.os_only: print('Fresh CE_STORAGE: Kodi setup, add-ons and settings need to be restored/reinstalled separately.')
    if not extras: print('No prior Android BT/MAC exports were present; normal Android reboot can refresh them if Toolbox export module is installed.')
    print('Test CoreELEC using the existing Android switcher only after reviewing this result.')

if __name__=='__main__': finish(main)
