#!/usr/bin/env python3
"""Restore all four CoreELEC partitions from a verified same-device backup."""
from ce_common import *

def main():
    p=base_parser(__doc__); p.add_argument('--backup',required=True,type=Path); m=p.add_mutually_exclusive_group(); m.add_argument('--yes',action='store_true'); m.add_argument('--dry-run',action='store_true'); a=p.parse_args()
    d=Device(a.serial); state=d.preflight(); folder=a.backup.expanduser().resolve(); entries=verify_backup(folder,state)
    slot=state['ce_slot']; order=('CE_STORAGE','CE_FLASH','dtbo'+slot,'boot'+slot)
    print('Restore plan: '+', '.join(order)+' (full partitions). Current CoreELEC data will be overwritten.')
    if not a.yes: print('DRY RUN: no device writes.'); return
    d.guard(state)
    for n in order:
        d.guard(state); e=entries[n]; d.write(n,folder/(n+'.img.gz'),e['raw_bytes'],e['raw_sha256'])
    d.guard(state)
    for n,e in entries.items(): require(d.device_hash(n,e['raw_bytes'])==e['raw_sha256'],'Final restore read-back mismatch: '+n)
    print('RESTORE VERIFIED. Live Android boot environment, GPT and misc unchanged. No reboot issued.')
    print('Keep Android as default; use your existing switcher to test the restored CoreELEC.')

if __name__=='__main__': finish(main)
