#!/usr/bin/env python3
"""Extract the verified original Pages tar, with no checkout/build or deployment."""
import argparse
from pathlib import Path
import shutil
import tarfile
import zipfile
from checkpoint_db import hash_file

ZIP_HASH = 'c81db59171c6b5a2c14612429aad28c534c419391241a91167915b809592c569'
TAR_HASH = '7894e7cdc82bd35c7f50dcf9fb03a4cf246b77e012eb21839b557f1f58cb8b3e'
REQUIRED = {'index.html','app.js','data/meta.json','data/item/2770.json','data/house/7/snap/1797602520.json'}

def extract(source, target):
    if hash_file(source)!=ZIP_HASH:
        raise ValueError('Wrong incident ZIP')
    with zipfile.ZipFile(source) as z:
        if z.namelist()!=['artifact.tar']:
            raise ValueError('Unexpected ZIP content')
        with z.open('artifact.tar') as src, target.open('xb') as dst:
            try:
                shutil.copyfileobj(src,dst,1024*1024)
            except Exception:
                dst.close();target.unlink();raise
    try:
        if hash_file(target)!=TAR_HASH:
            raise ValueError('Wrong original Pages tar')
        paths=set()
        with tarfile.open(target,mode='r|*') as t:
            for m in t:
                n=m.name.removeprefix('./')
                if n.startswith('/') or '..' in n.split('/') or not (m.isfile() or m.isdir()):
                    raise ValueError('Unexpected archive member')
                if m.isfile():
                    if n in paths: raise ValueError('Repeated path in original tar')
                    paths.add(n)
        if len(paths)!=59405 or not REQUIRED <= paths:
            raise ValueError('Original site inventory incomplete')
    except Exception:
        target.unlink();raise
    print(f'Original Pages package verified: {len(paths)} files, SHA-256 {TAR_HASH}')

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('source',type=Path);p.add_argument('target',type=Path);a=p.parse_args();extract(a.source,a.target)
