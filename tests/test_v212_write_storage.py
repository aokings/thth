"""Corrupt private storage never authorizes work or redirects managed Git."""
import copy
import hashlib
import json
from pathlib import Path
import os
import shutil
import stat
from types import SimpleNamespace
import pytest
from thth import worker as jobs, managed_repo, server_files
from thth.report_service import ReportServiceError
from tests.test_v212_server_writes import env, remote, publisher, draft, writes


def tree_bytes(path):
    return {str(p.relative_to(path)):p.read_bytes() for p in path.rglob('*') if p.is_file()}


@pytest.mark.parametrize('store',['clone','bare'])
@pytest.mark.parametrize('entry',['objects','refs','HEAD','config','packed-refs','index','logs/HEAD','objects/info/commit-graph'])
@pytest.mark.parametrize('attack',['symlink','hardlink','fifo'])
def test_git_store_redirects_refused_before_any_write(env,tmp_path,store,entry,attack):
    draft(env)
    clone,origin=managed_repo.locations('alpha');base=clone/'.git' if store=='clone' else origin
    target=base/entry;target.parent.mkdir(parents=True,exist_ok=True)
    outside=tmp_path/'outside';outside.mkdir()
    if target.is_dir():
        if attack=='hardlink':
            # A regular leaf inside the directory can alias an external inode.
            target=target/'aliased';source=outside/'value';source.write_bytes(b'outside')
        else:
            shutil.move(str(target),str(outside/'store'));source=outside/'store'
    else:
        source=outside/'value';source.write_bytes(target.read_bytes() if target.exists() else b'outside')
        target.unlink(missing_ok=True)
    if attack=='symlink':target.symlink_to(source,target_is_directory=source.is_dir())
    elif attack=='hardlink':os.link(source,target)
    else:os.mkfifo(target,0o600)
    before=tree_bytes(outside)
    with pytest.raises((OSError,ValueError)):managed_repo.validate(clone)
    with pytest.raises(ReportServiceError):
        writes.execute(env['context'],dict(operation='draft_put',account='alpha',body='second body',publish_at='2030-01-01T12:00:00+09:00'))
    assert tree_bytes(outside)==before
    assert len(list((clone/'queue').glob('*.md')))==1


# 6.2.0: 3.12.0 までの承認 job を起動時に期限切れにする処理は外した（L17）。残った job には触らない（記録のまま）。
def test_worker_start_leaves_leftover_jobs_untouched(env,remote,publisher):
    directory=Path(env['root'])/'state'/'alpha'/'approval-jobs';directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    path=directory/('q'*43+'.json');raw=json.dumps(dict(schema_version=1,job_id='q'*43,status='pending'))
    path.write_text(raw);path.chmod(0o600)
    assert jobs.command(SimpleNamespace(once=True,credentials=str(env['path'])))==0
    assert path.read_text()==raw
    assert publisher==[] and all(kind!='session' for kind,_ in remote.calls)


def test_storage_walk_ignores_entries_that_vanish(env,monkeypatch):
    # git の自動 gc が作る短命な maintenance.lock が listdir と stat の間に消えても
    # 検証は落ちない（CI で実際に競合した）。危険な実在 entry の拒否は上の試験のまま。
    draft(env)
    clone,origin=managed_repo.locations('alpha')
    real=os.listdir
    monkeypatch.setattr(managed_repo.os,'listdir',lambda fd:real(fd)+['maintenance.lock'] if isinstance(fd,int) else real(fd))
    assert managed_repo.validate(clone)==(clone,origin)
    response=writes.execute(env['context'],dict(operation='draft_put',account='alpha',body='second body',publish_at='2030-01-01T12:00:00+09:00'))
    assert response['account']=='alpha'
