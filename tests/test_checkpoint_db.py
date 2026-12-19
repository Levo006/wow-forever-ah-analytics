import gzip,json,sqlite3,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from scripts import checkpoint_db as chk

def release(tag,id=1,ts='2026-12-18T00:10:00Z',draft=False,sha='a'*64):
    return {'tag_name':tag,'id':id,'draft':draft,'published_at':None if draft else ts,'created_at':'2026-12-16T15:08:00Z','assets':[{'name':chk.FILE,'digest':'sha256:'+sha,'state':'uploaded'}],'body':chk.PREFIX+json.dumps({'tag':tag,'sha256':sha,'max_ts':124,'snapshots':1})}

class CheckpointTests(unittest.TestCase):
    def test_lookup_published_time_not_git_commit_time(self):
        earlier=release('ah-db-v2-100-1-market',id=1)
        newer=release('ah-db-v2-101-1-market',id=2,ts='2026-12-18T00:20:00Z')
        draft=release('ah-db-v2-102-1-market',id=3,draft=True)
        self.assertEqual(chk.choose([newer,draft,earlier]),newer)
    def test_invalid_newest_does_not_fall_back(self):
        old=release('ah-db-v2-100-1-market',id=1)
        new=release('ah-db-v2-101-1-market',id=2);new['body']=''
        with self.assertRaises(ValueError):chk.choose([old,new])
        with self.assertRaises(ValueError):chk.choose([])
    def test_verified_restore_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            d=Path(td); src=d/'source'; src.mkdir(); db=src/'db.sqlite'
            with sqlite3.connect(db) as c:
                c.execute('create table snapshots(ts integer)');c.execute('insert into snapshots values (124)')
            gz=src/chk.FILE
            with gzip.open(gz,'wb') as f:f.write(db.read_bytes())
            r=release('ah-db-v2-100-1-bootstrap',sha=chk.hash_file(gz))
            target=d/'data/ah.sqlite'
            def download(*args):
                if args[:2]==('release','download'):
                    (Path(args[-1])/chk.FILE).write_bytes(gz.read_bytes());return ''
                raise AssertionError(args)
            with patch.object(chk,'releases',return_value=[r]),patch.object(chk,'gh',side_effect=download):
                chk.restore('owner/repo',target);self.assertEqual(target.read_bytes(),db.read_bytes())
                with self.assertRaises(FileExistsError):chk.restore('owner/repo',target)
            target.unlink();r['assets']=[]
            with patch.object(chk,'releases',return_value=[r]),patch.object(chk,'gh',side_effect=download):
                with self.assertRaises(ValueError):chk.restore('owner/repo',target)
                self.assertFalse(target.exists())
    def test_existing_tag_is_never_touched(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'existing.db';p.touch();tag='ah-db-v2-101-1-market'
            with patch.object(chk,'gh') as gh,patch.object(chk,'releases',return_value=[release(tag)]):
                with self.assertRaises(FileExistsError):chk.publish('owner/repo',p,tag)
                gh.assert_not_called()
    def test_broken_draft_never_promoted(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'test.db'
            with sqlite3.connect(p) as c:
                c.execute('create table snapshots(ts integer)');c.execute('insert into snapshots values (124)')
            tag='ah-db-v2-100-1-market'
            with patch.dict('os.environ',{'GITHUB_SHA':'abc'}),patch.object(chk,'gh',return_value='') as gh,patch.object(chk,'releases',side_effect=[[],[release(tag,draft=True)]]):
                with self.assertRaises(ValueError):chk.publish('owner/repo',p,tag)
                self.assertEqual([call.args[:2] for call in gh.call_args_list],[('release','create')]); self.assertNotIn('--clobber',gh.call_args.args)

    def rolling(self,run,market_ts):
        r=release(f'ah-db-v2-{run}-1-market',id=run,ts=f'2026-12-18T00:{run:02d}:00Z')
        m=chk.marker(r); m.update(max_ts=market_ts,retention=chk.ROLLING_POLICY);r['body']=chk.PREFIX+json.dumps(m)
        return r

    def test_retention_keeps_eight_plus_bootstrap_and_previous_distinct(self):
        rotating=[self.rolling(i,100+i if i<3 else 200) for i in range(1,13)]
        bootstrap=release('ah-db-v2-100-1-bootstrap',id=15,ts='2026-12-17T20:00:00Z')
        incident=release('ah-safety-49949685199',id=16)
        unmarked=release('ah-db-v2-100-1-market',id=17,ts='2026-12-17T21:02:00Z')
        anchors,prune=chk.retention_plan(rotating+[bootstrap,incident,unmarked]); self.assertEqual([r['id'] for r in anchors],[12,2]); self.assertEqual([r['id'] for r in prune],[4,3,1]);
        with patch.object(chk,'releases',return_value=rotating+[bootstrap,incident,unmarked]),patch.object(chk,'gh') as gh:
            chk.prune('owner/repo');gh.assert_not_called()

    def test_retention_does_not_delete_if_verification_or_recheck_fail(self):
        rotating=[self.rolling(i,100+i) for i in range(1,11)]
        with patch.object(chk,'releases',return_value=rotating),patch.object(chk,'download_and_check',side_effect=ValueError('bad retained bytes')),patch.object(chk,'gh') as gh:
            with self.assertRaises(ValueError): chk.prune('owner/repo',True)
            gh.assert_not_called()
        with patch.object(chk,'releases',side_effect=[rotating,rotating[:-1]]),patch.object(chk,'download_and_check',return_value=None),patch.object(chk,'gh') as gh:
            with self.assertRaises(RuntimeError): chk.prune('owner/repo',True)
            gh.assert_not_called()
        with patch.object(chk,'releases',return_value=rotating),patch.object(chk,'download_and_check',return_value=None) as verified,patch.object(chk,'gh') as gh:
            chk.prune('owner/repo',True); self.assertEqual(verified.call_count,2)
            self.assertEqual([c.args[:3] for c in gh.call_args_list],[('release','delete','ah-db-v2-2-1-market'),('release','delete','ah-db-v2-1-1-market')])
