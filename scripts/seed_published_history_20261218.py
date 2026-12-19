#!/usr/bin/env python3
"""One-time incident import; append only frozen, published chart data and gap annotations."""
import argparse, gzip, json, re, sys, tarfile, zipfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from ahanalytics import db
from scripts.checkpoint_db import hash_file
PUBLISHED_SHA='c81db59171c6b5a2c14612429aad28c534c419391241a91167915b809592c569'
END_BACKUP=1797465720
PUBLISHED_TS=1797602520

def seed(target,old,inventory):
    assert hash_file(old)==PUBLISHED_SHA
    index=json.loads(inventory.read_text()); assert len(index)==12 and sum(len(x['missing']) for x in index.values())==216
    assert target.is_file()
    con=db.connect(str(target));
    with db.transaction(con):
        assert con.execute('SELECT COUNT(*) FROM published_history').fetchone()[0]==0
        assert con.execute('SELECT COUNT(*) FROM recovery_gaps').fetchone()[0]==0
        count=0; snapshots={}; manifests={}; exported_at=None
        with zipfile.ZipFile(old) as z, tarfile.open(fileobj=z.open('artifact.tar'),mode='r|*') as tar:
            for m in tar:
                name=m.name.removeprefix('./'); match=re.fullmatch(r'data/item/(\d+)\.json',name)
                if not m.isfile():continue
                if name=='data/meta.json':
                    exported_at=json.load(tar.extractfile(m))['generated_at']; continue
                snap=re.fullmatch(r'data/house/(\d+)/snap/(\d+)\.json',name)
                if snap and int(snap[2])==PUBLISHED_TS:
                    snapshots[int(snap[1])]=gzip.compress(tar.extractfile(m).read(),mtime=0); continue
                manifest=re.fullmatch(r'data/house/(\d+)/snapshots\.json',name)
                if manifest and manifest[1] in index:
                    manifests[int(manifest[1])]=next(s for s in json.load(tar.extractfile(m)) if s['ts']==PUBLISHED_TS and s['file']);continue
                if not match:continue
                x=json.load(tar.extractfile(m)); iid=int(match.group(1));assert x['item']['id']==iid
                ref={'name':x['item'].get('name'),'name_en':x['item'].get('name_en'),'exported_at':PUBLISHED_TS,'history':x['history']}
                con.execute('INSERT INTO published_history(item_id,payload) VALUES (?,?)',(iid,json.dumps(ref,ensure_ascii=False,separators=(',',':'))));count+=1
        assert count==8028 and set(snapshots)==set(manifests)=={int(h) for h in index}
        assert type(exported_at) is int and exported_at>=PUBLISHED_TS
        for h, payload in snapshots.items():
            con.execute('INSERT INTO published_snapshots VALUES (?,?,?,?)',(h,PUBLISHED_TS,json.dumps(manifests[h]),payload))
        for h,v in index.items():
            hid=int(h); first=v['after'][0]['snapshot']['ts']; fresh=v['journal']['source_ts']; assert END_BACKUP<first<PUBLISHED_TS<fresh
            for a,b,n in ((END_BACKUP,first,len(v['missing'])),(PUBLISHED_TS,fresh,None)):
                assert con.execute('SELECT COUNT(*) FROM snapshots WHERE house_id=? AND ts IN (?,?) AND complete=1',(hid,a,b)).fetchone()[0]==2
                con.execute('INSERT INTO recovery_gaps(house_id,after_ts,before_ts,missing_full) VALUES (?,?,?,?)',(hid,a,b,n))
    con.execute('PRAGMA wal_checkpoint(TRUNCATE)'); assert con.execute('PRAGMA quick_check').fetchone()[0]=='ok';con.close()
    print('Frozen item chart series:',count,'marked house intervals: 24')

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('db',type=Path);p.add_argument('old_pages',type=Path);p.add_argument('inventory',type=Path);a=p.parse_args();seed(a.db,a.old_pages,a.inventory)
