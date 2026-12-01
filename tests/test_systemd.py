"""`thth systemd <account>`（設計 §3.2・masaru 指摘 2026-09-09）。

台帳から `.timer` unit を機械的に出す。手で書くと刻みがずれる（実際に旧
`systemd/thth@nigamilab-threads.timer` は毎時になっていた）ので、生成に一本化した。
"""
from __future__ import annotations

from tests.conftest import run_thth
from thth import systemd_gen


def test_offset_minutesは決定的():
    a = systemd_gen.offset_minutes("nigamilab-threads", 10)
    b = systemd_gen.offset_minutes("nigamilab-threads", 10)
    assert a == b
    assert 0 <= a < 10


def test_offset_minutesはアカウントごとにずれる():
    """設計 §3.2: アカウントごとに起点をずらす（git の pull/push と Meta への
    当たりを重ねない）。実在する 4 アカウントで衝突しないことを固定する。"""
    names = ["nigamilab-threads", "asmon-kanto-threads", "kopicha-threads", "masaru-threads"]
    offsets = [systemd_gen.offset_minutes(n, 10) for n in names]
    assert len(set(offsets)) == len(names)  # 全部ばらける


def test_offset_minutesはPYTHONHASHSEEDに依らない():
    """組み込み hash() は使わない（プロセスごとに変わると再現しない）。sha256 な
    ので同じ入力なら常に同じ出力。"""
    import hashlib
    expected = int(hashlib.sha256(b"nigamilab-threads").hexdigest()[:8], 16) % 10
    assert systemd_gen.offset_minutes("nigamilab-threads", 10) == expected


def test_見回りのtimerは毎分の0秒に起こす():
    """6.2.0: 口座ごとの 10 分の timer の代わりに、毎分の見回り 1 本（設計 起こし方 §5-2）。"""
    text = systemd_gen.render_tick_timer()
    assert "OnCalendar=*:*:00" in text
    assert "AccuracySec=1s" in text
    assert "Unit=thth-tick.service" in text
    assert "Persistent=true" not in text  # 止まっていた間の分を後から一度に起こさない
    assert "WantedBy=timers.target" in text


def test_見回りのtimerは夜を絞らない():
    """静かな時間帯は unit 側で絞らない（select だけが見る・設計 §3.2 の裁定は 6.2.0 でも同じ）。"""
    text = systemd_gen.render_tick_timer()
    assert "07.." not in text
    assert "22:00" not in text


def test_見回りのserviceはtickを呼ぶoneshot():
    text = systemd_gen.render_tick_service()
    assert "Type=oneshot" in text
    assert "thth tick" in text
    assert "TimeoutStartSec=960" in text


def test_cli_thth_systemdは口座ごとのtimerを前向きに断る(isolated_account):
    result = run_thth(["systemd", isolated_account["name"]])
    assert result.returncode == 2
    assert not result.stdout
    assert "per_account_timer_retired" in result.stderr
    assert "thth systemd --tick" in result.stderr  # 通す直し方
    assert "もっと良く" in result.stderr


def test_cli_thth_systemd_tickは見回りの単位を出す():
    timer = run_thth(["systemd", "--tick"])
    assert timer.returncode == 0, timer.stderr
    assert "OnCalendar=*:*:00" in timer.stdout
    service = run_thth(["systemd", "--tick", "--service"])
    assert service.returncode == 0, service.stderr
    assert "thth tick" in service.stdout


def test_cli_thth_systemdは台帳が無ければexit2():
    result = run_thth(["systemd", "no-such-account"])
    assert result.returncode == 2
