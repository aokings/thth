"""口座の repo（レーンの clone）に打つ git の共通の設定。

**自動の gc を止める**（運用 #7497・2026-11-11）。VM のレーンの repo は部分 clone
（`partialclonefilter=blob:none`）で、git 2.43 の自動の gc が reflog だけから辿れる
commit を消したあと commit-graph がその commit を指したまま残り、`git log` が落ちて
はてなの記事が `article_not_committed` で止まった（11/7 asmon・11/11 kopicha と
nigamilab）。壊れるのは部分 clone の repo だけで、引き金は道具の commit・fetch・
rebase のあとに走る自動の gc。道具の打つ git では自動の gc を走らせない
（repo の設定は書き換えない。人が手で打つ git には効かない）。
掃除は要らない: 記事と台帳の repo で、溜まるのは小さな loose object だけ。

**部分 clone は repo の設定でも止める**（運用 #10425・2026-11-29）。道具の外の git（運用が手で打つ git など）の
自動の gc で 11/29 にも asmon の写しが壊れ、関東の 4 口が 1 時間 repo_sync_failed になった（3 回目）。部分 clone
（`remote.origin.partialclonefilter` がある repo）だけ、同期のたびに repo の設定の `gc.auto=0`・`maintenance.auto=false`
を確かめて書く。ふつうの clone は書き換えない。
"""
import subprocess

NO_AUTO_GC = ("-c", "gc.auto=0", "-c", "maintenance.auto=false")


def git(repo_dir, *args):
    """`git -C <repo> <自動の gc を止める設定> <args>` の argv。"""
    return ["git", *NO_AUTO_GC, "-C", str(repo_dir), *args]


def keep_partial_clone_from_auto_gc(repo_dir) -> bool:
    """部分 clone なら repo の設定で自動の gc を止める。書いたら True。読めない・ふつうの clone は何もしない。"""
    def config(*args):
        # `-c gc.auto=0` を付けると `--get` がその値を読んでしまうので、ここは repo の設定（--local）だけを見る。
        return subprocess.run(["git", "-C", str(repo_dir), "config", "--local", *args],
                              capture_output=True, text=True, timeout=15)
    try:
        if config("--get", "remote.origin.partialclonefilter").returncode != 0:
            return False
        wrote = False
        for key, value in (("gc.auto", "0"), ("maintenance.auto", "false")):
            if config("--get", key).stdout.strip() != value:
                wrote = config(key, value).returncode == 0 or wrote
        return wrote
    except (OSError, subprocess.SubprocessError):
        return False
