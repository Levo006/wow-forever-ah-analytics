#!/usr/bin/env python3
"""Rebuild the checked incident candidate from the three pinned repository sources."""
import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import sys
import tarfile
import zipfile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from ahanalytics import db
from scripts.checkpoint_db import hash_file
from scripts.seed_published_history_20261218 import END_BACKUP, PUBLISHED_SHA, PUBLISHED_TS, seed

INPUT_HASHES = ('abf5e463d35fe62307da71960a10bb40931f209000adaf6c6c4a61eef7d4d71f',
                'a88273e40c8ef456f361dac1ba4968e34dce8330b91df2a0d413fbba4eeac8a1',
                '6701932a2223b5fc5ce1a937a4577f9be44325431825c9bde316e831c8113026')
HOUSES = {6:110,7:111,9:113,10:114,12:116,13:117,15:119,16:120,17:121,18:123,19:124,20:125}
OLD_NAME = 'pages-50320188989-17236069725.zip'
PRICE = ('min','p10','median','mean','max','quantity','auctions','lowest','sample_n','reference_low','reference_high')
SNAP = ('ts','source','item_count','auction_count','total_value','imported_at','complete','source_min_ts','source_max_ts','payload_hash')
ITEM = ('name','name_en','quality','class_id','class_name','subclass_id','subclass_name','icon','item_level','is_commodity','catalog_build','catalog_state','catalog_test','binding','required_level','slot')
H_PATH=re.compile(r'data/house/(\d+)/(?:snapshots\.json|snap/\d+\.json)\Z')

def bounded_read(z,n):
    with z.open(n) as f:return f.read()

def archive_contents(data, catalog=False):
    chosen={}
    with zipfile.ZipFile(io.BytesIO(data)) as z, tarfile.open(fileobj=z.open('artifact.tar'),mode='r|*') as t:
        for m in t:
            name=m.name.removeprefix('./'); match=H_PATH.fullmatch(name)
            if m.isfile() and (name=='data/meta.json' or catalog and name=='data/catalog.json' or match and int(match[1]) in HOUSES):
                chosen[name]=t.extractfile(m).read()
    return chosen

def original_rows(data):
    obj=json.loads(data)
    rows=[dict(zip(obj['cols'],r)) for r in obj['rows']]
    for r in rows:r.update(sample_n=1,reference_low=r['min'],reference_high=r['min']);r.pop('prev_min',None)
    return rows,obj['ladders']

def run_record(c,run,rid):
    manifest={k:v for k,v in run.items() if k!='id'}
    old=c.execute('SELECT manifest FROM market_runs WHERE id=?',(rid,)).fetchone()
    if old:
        if json.loads(old[0])!=manifest:raise ValueError('Conflicting run at existing ID')
        return
    c.execute('INSERT INTO market_runs(id,started_at,finished_at,region,ruleset,status,manifest) VALUES(?,?,?,?,?,?,?)',
              (rid,*(run.get(k) for k in ('started_at','finished_at','region','ruleset','status')),json.dumps(manifest,separators=(',',':'))))

def snapshot(c,h,s,px,lad,run_id,known_id=None):
    assert s['complete']==1 and s['source']=='battlenet' and not db.snapshot_exists(c,h,s['ts'])
    assert len(px)==len(lad)==s['item_count'] and {str(r['item_id']) for r in px}==set(lad)
    assert sum(r['auctions'] for r in px)==s['auction_count'] and sum(r['min']*r['quantity'] for r in px)==s['total_value']
    fields=('id','house_id','run_id',*SNAP)
    result=c.execute('INSERT INTO snapshots('+','.join(fields)+') VALUES('+','.join('?' for _ in fields)+')',(known_id,h,run_id,*(s.get(k) for k in SNAP)))
    c.executemany('INSERT INTO prices(house_id,item_id,ts,'+','.join(PRICE)+') VALUES ('+','.join('?' for _ in range(3+len(PRICE)))+')',((h,r['item_id'],s['ts'],*(r.get(k) for k in PRICE)) for r in px))
    c.executemany('INSERT INTO ladders(snapshot_id,item_id,data) VALUES(?,?,?)',((result.lastrowid,int(k),json.dumps(v,separators=(',',':'))) for k,v in lad.items()))

def scan(archives,stage):
    if hash_file(archives)!=INPUT_HASHES[1]: raise ValueError('Wrong Pages rescue artifact')
    spools=stage/'prices';spools.mkdir();old_zip=stage/'prior-pages.zip'
    recovered={h:{} for h in HOUSES}; runs={}; old_manifest={}
    with zipfile.ZipFile(archives) as z:
        entries=z.read('saved.txt').decode().splitlines(); expected={a['id']:a['digest'] for a in json.loads(z.read('source.json'))};assert len(entries)==len(set(entries))==24 and OLD_NAME in entries
        for entry in sorted(entries):
            data=bounded_read(z,entry); digest=hashlib.sha256(data).hexdigest();assert 'sha256:'+digest==expected[int(entry.removesuffix('.zip').rsplit('-',1)[1])]
            old=entry==OLD_NAME
            if old:assert digest==PUBLISHED_SHA;old_zip.write_bytes(data)
            files=archive_contents(data,old); meta=json.loads(files['data/meta.json']); hs={x['id']:x for x in meta['houses'] if x.get('ruleset_key')};assert set(hs)==set(HOUSES)
            for run in meta['market_runs']:
                rid=run['id']; assert rid not in runs or runs[rid]==run;runs[rid]=run
            if old:
                cat=json.loads(files['data/catalog.json']); catalog={r[0]:dict(zip(cat['cols'],r)) for r in cat['rows']}
                last_run_ids={m['id'] for m in meta['market_runs']}
            for h,x in hs.items():
                stamp=x['last_ts']; assert x['ext_id']==f'eu-{HOUSES[h]}'
                mf=json.loads(files[f'data/house/{h}/snapshots.json'])
                if old:old_manifest[h]=mf
                if not END_BACKUP<stamp<=PUBLISHED_TS:continue
                s=next(v for v in mf if v['ts']==stamp)
                if not(s['file'] and s['complete']==1 and s['has_ladder']):continue
                rx=files[f'data/house/{h}/snap/{stamp}.json']
                path=spools/f'{h}-{stamp}.json'
                if stamp in recovered[h]:
                    assert original_rows(path.read_bytes())==original_rows(rx)
                path.write_bytes(rx); recovered[h][stamp]=(s,path)
    assert sum(len(x) for x in recovered.values())==239
    info = dict(archives={h:{stamp:s for stamp,(s,_) in by.items()} for h,by in recovered.items()},runs=runs,old_manifest=old_manifest,catalog=catalog,last_run_ids=sorted(last_run_ids))
    (stage/'scan.json').write_text(json.dumps(info));print('Verified scan:',sum(len(x) for x in recovered.values()),'complete published snapshots',flush=True)

def merge(base,journal,target,stage):
    if target.exists():raise FileExistsError(target)
    for src,expected in ((base,INPUT_HASHES[0]),(journal,INPUT_HASHES[2])):
        if hash_file(src)!=expected: raise ValueError(f'Wrong pinned input: {src.name}')
    p=stage/'working.sqlite';old_zip=stage/'prior-pages.zip';inventory=stage/'inventory.json'
    info=json.loads((stage/'scan.json').read_text());spools=stage/'prices';
    recovered={h:{int(stamp):(s,spools/f'{h}-{stamp}.json') for stamp,s in info['archives'][str(h)].items()} for h in HOUSES}
    runs={int(i):run for i,run in info['runs'].items()}; old_manifest={int(i):m for i,m in info['old_manifest'].items()}; catalog={int(i):r for i,r in info['catalog'].items()}; last_run_ids=info['last_run_ids']
    with gzip.open(base,'rb') as f,p.open('xb') as out:shutil.copyfileobj(f,out)
    c=db.connect(str(p)); assert c.execute('SELECT COUNT(*) FROM snapshots').fetchone()[0]==1272
    counts=[]; current={}; seen=set()
    with zipfile.ZipFile(journal) as j,db.transaction(c):
        manifest=json.loads(j.read('journal-manifest.json'))
        def original(h,stamp):
            s,path=recovered[h][stamp];rows,ladders=original_rows(path.read_bytes()); snapshot(c,h,s,rows,ladders,s['run_id'],s['id']);seen.update(r['item_id'] for r in rows);counts.append(len(rows))
        for rid in sorted(last_run_ids):run_record(c,runs[rid],rid)
        for h in HOUSES:
            original(h,PUBLISHED_TS)
        assert sum(counts)==59632
        db.refresh_summary(c,list(HOUSES))
        for rid in sorted({s['run_id'] for by in recovered.values() for t,(s,p) in by.items() if t!=PUBLISHED_TS}):run_record(c,runs[rid],rid)
        for h,by in recovered.items():
            for stamp in sorted(set(by)-{PUBLISHED_TS}):original(h,stamp)
        assert sum(counts)==1181997
        runid=c.execute('SELECT MAX(id)+1 FROM market_runs').fetchone()[0]
        source={k:manifest[k] for k in ('started_at','finished_at','endpoints')}
        source.update(version=1,region='eu',ruleset=1,status=manifest['market_run_status'],origin='isolated_battlenet',github_run_id=manifest['github_run_id'],expected_houses=manifest['expected_market_houses']+[112,115,118],groups=[dict(key=str(ext),house_id=h,expected=1,valid=1,complete=True,activation='complete',ts=manifest['saved'][str(ext)]['source_ts']) for h,ext in HOUSES.items()]);run_record(c,source,runid)
        for h,ext in HOUSES.items():
            ref=manifest['saved'][str(ext)]; raw=j.read(ref['file']); assert hashlib.sha256(raw).hexdigest()==ref['sha256']
            x=json.loads(gzip.decompress(raw)); s=x['snapshot']; assert s['ts']==ref['source_ts']>PUBLISHED_TS and x['source_house']==ext
            snapshot(c,h,s,x['prices'],x['ladders'],runid);seen.update(r['item_id'] for r in x['prices']);counts.append(len(x['prices']))
            available=set(recovered[h]);full={r['ts'] for r in old_manifest[h] if END_BACKUP<r['ts']<=PUBLISHED_TS and r['complete']==1};assert available<=full
            current[h]={'after':[{'snapshot':{'ts':min(available)}}],'journal':{'source_ts':s['ts']},'missing':sorted(full-available)}
        assert len(counts)==251 and sum(counts)==1243165 and sum(len(r['missing']) for r in current.values())==216
        for iid in sorted(seen):
            row=catalog.get(iid) or {};c.execute('INSERT OR IGNORE INTO items(id,'+','.join(ITEM)+') VALUES('+','.join('?' for _ in range(len(ITEM)+1))+')',(iid,*(row.get(k) for k in ITEM)))
        db.refresh_summary(c,list(HOUSES));db.bump_data_version(c)
    assert c.execute('PRAGMA quick_check').fetchone()[0]=='ok' and not c.execute('PRAGMA foreign_key_check').fetchall()
    c.execute('PRAGMA wal_checkpoint(TRUNCATE)');c.close();inventory.write_text(json.dumps(current));seed(p,old_zip,inventory);p.rename(target)
    print('Verified reconstruction, market rows appended:',sum(counts),'database SHA-256:',hash_file(target))

if __name__=='__main__':
    p=argparse.ArgumentParser(); subs=p.add_subparsers(dest='mode',required=True)
    s=subs.add_parser('scan');s.add_argument('pages',type=Path);s.add_argument('stage',type=Path)
    m=subs.add_parser('merge');m.add_argument('base',type=Path);m.add_argument('journal',type=Path);m.add_argument('target',type=Path);m.add_argument('stage',type=Path)
    a=p.parse_args()
    if a.mode=='scan':scan(a.pages,a.stage)
    else:merge(a.base,a.journal,a.target,a.stage)
