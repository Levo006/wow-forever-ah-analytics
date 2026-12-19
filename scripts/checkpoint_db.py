#!/usr/bin/env python3
"""GitHub release checkpoints. Never replace or delete an active asset."""
import argparse
import datetime as dt
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile

PREFIX='AH-CHECKPOINT-V2\n'
TAG=re.compile(r'ah-db-v2-[0-9]+-[0-9]+-(?:market|metadata|bootstrap)\Z')
HASH=re.compile(r'[0-9a-f]{64}\Z')
FILE='ah.sqlite.gz'
ROLLING_POLICY='verified-v2-last-eight'
KEEP_COUNT=8

def gh(*args):
    return subprocess.check_output(['gh',*args],text=True)

def hash_file(path):
    with path.open('rb') as f:
        h=hashlib.sha256()
        for data in iter(lambda:f.read(1024*1024),b''): h.update(data)
        return h.hexdigest()

def check_sqlite(path):
    with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True) as con:
        if con.execute('PRAGMA quick_check').fetchall()!=[('ok',)]: raise ValueError('SQLite integrity check failed')
        n,ts=con.execute('SELECT COUNT(*),MAX(ts) FROM snapshots').fetchone()
        if not n: raise ValueError('Refusing empty history')
        return {'snapshots':n,'max_ts':ts}

def marker(release):
    tag=release.get('tag_name',''); text=release.get('body') or ''
    if not (TAG.fullmatch(tag) and text.startswith(PREFIX)): return None
    m=json.loads(text[len(PREFIX):]);
    if not isinstance(m,dict) or m.get('tag')!=tag or not HASH.fullmatch(m.get('sha256','')) or not all(type(m.get(k)) is int and m[k]>0 for k in ('snapshots','max_ts')): raise ValueError('Invalid checkpoint manifest')
    return m

def ordered(releases):
    candidates=[]
    for r in releases:
        if r.get('draft') or not r.get('published_at'): continue
        if not TAG.fullmatch(r.get('tag_name','')): continue
        # Include any published v2 tag even if damaged: a broken newest tag must stop, not roll back.
        stamp=dt.datetime.fromisoformat(r['published_at'].replace('Z','+00:00'))
        candidates.append((stamp,int(r['id']),r))
    return [row[2] for row in sorted(candidates,key=lambda x:x[:2],reverse=True)]

def choose(releases):
    candidates=ordered(releases)
    if not candidates: raise ValueError('No verified checkpoint selected; no seed/old fallback')
    r=candidates[0]
    if marker(r) is None: raise ValueError('Newest checkpoint has no verified marker')
    return r

def download_and_check(release, folder):
    m=marker(release)
    if not m: raise ValueError('Checkpoint marker missing')
    assets=[a for a in release['assets'] if a['name']==FILE]
    if len(assets)!=1 or assets[0].get('state')!='uploaded' or assets[0].get('digest')!='sha256:'+m['sha256']:
        raise ValueError('Checkpoint asset missing or remote digest mismatch')
    gh('release','download',m['tag'],'--pattern',FILE,'--dir',str(folder))
    z=folder/FILE
    if hash_file(z)!=m['sha256']: raise ValueError('Downloaded checkpoint digest mismatch')
    path=folder/'ah.sqlite'
    with gzip.open(z,'rb') as src,path.open('xb') as dest: shutil.copyfileobj(src,dest,1024*1024)
    if check_sqlite(path)!={k:m[k] for k in ('snapshots','max_ts')}: raise ValueError('Checkpoint contents differ from its manifest')
    return path

def releases(repo):
    return [r for page in json.loads(gh('api','--paginate','--slurp',f'repos/{repo}/releases?per_page=100')) for r in page]

def restore(repo,target):
    target=target.resolve(); target.parent.mkdir(parents=True,exist_ok=True)
    for suffix in ('','-wal','-shm'):
        if Path(str(target)+suffix).exists(): raise FileExistsError('Refusing to overwrite working database')
    with tempfile.TemporaryDirectory(dir=target.parent) as d:
        source=download_and_check(choose(releases(repo)),Path(d))
        # Same-filesystem hardlink fails if another process has created target; no overwrite window.
        os.link(source,target)

def publish(repo,path,tag):
    if not TAG.fullmatch(tag): raise ValueError('Invalid immutable release tag')
    if not path.is_file(): raise FileNotFoundError(path)
    if any(r.get('tag_name') == tag for r in releases(repo)):
        raise FileExistsError('Refusing to touch an existing release tag')
    with sqlite3.connect(path) as con:
        busy,_,_=con.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        if busy: raise ValueError('Database still has an active writer')
    stats=check_sqlite(path)
    with tempfile.TemporaryDirectory() as d:
        root=Path(d); z=root/FILE
        with path.open('rb') as src,gzip.open(z,'wb',compresslevel=6) as dest: shutil.copyfileobj(src,dest,1024*1024)
        sha=hash_file(z); manifest={'tag':tag,'sha256':sha,**stats}
        if not tag.endswith('-bootstrap'):
            manifest['retention']=ROLLING_POLICY
        gh('release','create',tag,str(z),'--draft','--prerelease','--target',os.environ['GITHUB_SHA'],'--title',tag,'--notes',PREFIX+json.dumps(manifest,separators=(',',':')))
        # Listing includes own drafts. Verify the remote bytes before publishing the new release.
        matching=[r for r in releases(repo) if r.get('tag_name')==tag and r.get('draft')]
        if len(matching)!=1 or marker(matching[0])!=manifest: raise ValueError('New draft checkpoint could not be verified')
        verified=root/'verified'; verified.mkdir(); download_and_check(matching[0],verified)
        gh('release','edit',tag,'--draft=false')
        check=choose(releases(repo))
        if marker(check)!=manifest: raise ValueError('New checkpoint did not become the published candidate')
        print('Published and verified checkpoint:',tag,sha)

def retention_plan(found):
    ranked=ordered(found)
    latest=choose(found)
    rolling=[]
    for r in ranked:
        tag=r['tag_name']
        if tag.endswith('-bootstrap'):
            continue
        try:
            m=marker(r)
        except (ValueError, TypeError):
            # An unverified tag is never touched.
            continue
        if m and m.get('retention')==ROLLING_POLICY:
            assets=[a for a in r.get('assets',[]) if a.get('name')==FILE]
            if len(assets)!=1 or assets[0].get('state')!='uploaded' or assets[0].get('digest')!='sha256:'+m['sha256']:
                raise ValueError('Rolling checkpoint has no valid remote asset; nothing may be pruned')
            rolling.append(r)
    if len(rolling)<=KEEP_COUNT:
        return [],[]
    current=marker(latest)
    # A metadata checkpoint for the same market time is not a previous market version.
    prior=next((r for r in ranked if r!=latest and marker(r) and marker(r)['max_ts']<current['max_ts']),None)
    if not prior:
        raise ValueError('No previous distinct checkpoint available; nothing may be pruned')
    return [latest,prior],[r for r in rolling[KEEP_COUNT:] if r not in (latest,prior)]

def prune(repo, commit=False):
    found=releases(repo)
    anchors, stale=retention_plan(found)
    if not stale:
        print('No checkpoint eligible for pruning');return
    if not commit:
        for r in stale: print('Would prune new rolling checkpoint only:',r['tag_name'])
        return
    with tempfile.TemporaryDirectory() as d:
        for r in anchors:
            with tempfile.TemporaryDirectory(dir=d) as folder:
                download_and_check(r,Path(folder))
    # Just before changes, re-read the same exact plan and stop on any concurrent change.
    if retention_plan(releases(repo)) != (anchors,stale):
        raise RuntimeError('The release list changed before pruning; no checkpoint was deleted')
    for r in stale:
        gh('release','delete',r['tag_name'],'--yes','--cleanup-tag')
        print('Pruned verified rolling checkpoint:',r['tag_name'])

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('mode',choices=['restore','publish','prune']);p.add_argument('--db',type=Path);p.add_argument('--tag');p.add_argument('--apply-retention',action='store_true');a=p.parse_args();repo=os.environ['GH_REPO']
    if a.mode=='prune':prune(repo,a.apply_retention)
    elif not a.db:p.error('--db is required for restore and publish')
    elif a.mode=='restore':restore(repo,a.db)
    else:publish(repo,a.db,a.tag or '')
