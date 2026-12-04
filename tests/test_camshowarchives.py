#!/usr/bin/env python3
"""camshowarchives adapter checks.

Offline (fixture, no network):
    python tests/test_camshowarchives.py
Live dry run against a real model timeline (uses config.json cookies_file):
    python tests/test_camshowarchives.py --live missytrig

Offline checks: import + registry, fixture parse with every field populated,
trap cards skipped, renamed card class raises ScraperDriftError, pagination
helpers. The live run goes through the real downloader stages
(enumerate_custom -> filter_new -> _download_custom_video) into a throwaway
output dir, then re-runs and expects zero new items.
"""
import argparse
import json
import logging
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True
try:
    sys.stdout.reconfigure(line_buffering=True)   # universal_downloader swaps stdout
except Exception:
    pass

import custom_scrapers as cs  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "camshowarchives_model_page1.html"
FIELDS = ("source", "username", "postid", "page_url", "download_hash",
          "host", "duration", "resolution", "published_at")

log = logging.getLogger("test_csa")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                    datefmt="%H:%M:%S")


def _scraper():
    s = cs.CamShowArchives(log)
    s.PAGE_SLEEP = 0.0
    return s


def missing_fields(item):
    return [f for f in FIELDS if getattr(item, f) in (None, "", 0, 0.0)]


def test_registered():
    assert cs.CamShowArchives in cs.ALL_SCRAPER_CLASSES
    names = [s.NAME for s in cs.load_scrapers(log, enabled_names=["camshowarchives"])]
    assert names == ["camshowarchives"], names


def test_fixture_parse():
    html = FIXTURE.read_text(encoding="utf-8")
    items = _scraper().parse_page(html, "fixture://page1", "missytrig")
    assert [i.postid for i in items] == [42477925, 42477288, 42475487, 34622540], [i.postid for i in items]
    for it in items:
        assert not missing_fields(it), (it.postid, missing_fields(it))
    a = items[0]
    assert a.source == "camshowarchives" and a.username == "missytrig"
    assert a.page_url == ("https://www.camshowarchives.com/recording/2026/12/03/"
                          "stripchat-missytrig-11-11-23/42477925")
    assert a.download_hash == "d1238b8f953a4fc887a426"
    assert a.host == "tezfiles" and items[1].host == "upstore"
    assert a.duration == 25 * 60 + 11 and items[1].duration == 3604
    assert a.resolution == "640x480"
    assert a.published_at == datetime(2026, 12, 3, 11, 11, 23, tzinfo=timezone.utc)
    assert a.host_filename == "Stripchat-Free.Chat-c-missytrig-2026.12.03.111123.mp4"
    assert a.global_id == "camshowarchives|42477925"
    assert cs.CamShowArchives.max_page(html) == 21
    assert items[3].download_hash == "34622540"      # legacy /download/<postid> pointer


def test_drift_raises():
    html = FIXTURE.read_text(encoding="utf-8").replace('class="recording"', 'class="recordingcard"')
    try:
        _scraper().parse_page(html, "fixture://renamed", "missytrig")
    except cs.ScraperDriftError as e:
        assert e.site == "camshowarchives"
        return
    raise AssertionError("renamed card class did not raise ScraperDriftError")


def test_deferred_payload():
    s = _scraper()
    items = s.parse_page(FIXTURE.read_text(encoding="utf-8"), "fixture://page1", "missytrig")
    for it in items:
        s._items[it.postid] = it
    v = cs.VideoRef(site="camshowarchives", video_id="42477925", video_url=items[0].page_url)
    assert s.extract_stream(v) is False and v.stream_kind == "deferred" and not v.stream_url
    assert v.deferred["download_hash"] == "d1238b8f953a4fc887a426"
    assert "tezfiles.com" not in json.dumps(v.deferred)


def run_offline() -> int:
    failed = 0
    for fn in (test_registered, test_fixture_parse, test_drift_raises, test_deferred_payload):
        try:
            fn()
            print(f"PASS {fn.__name__}", flush=True)
        except Exception as e:
            failed += 1
            print(f"FAIL {fn.__name__}: {type(e).__name__}: {e}")
    return failed


def run_live(user: str) -> int:
    import universal_downloader as ud
    real = ud.UniversalConfig.load(ROOT / "config.json")
    tmp = Path(tempfile.mkdtemp(prefix="csa_dryrun_"))
    cfg = ud.UniversalConfig(output_dir=str(tmp), enabled_sites=["camshowarchives"],
                             cookies_file=real.cookies_file, max_videos_per_site=100000,
                             camshowarchives_page_sleep=real.camshowarchives_page_sleep)
    reg = ud.SiteRegistry(ROOT / "sites.json", log)
    dl = ud.UniversalDownloader(cfg, reg, log)
    scraper = next(s for s in dl.custom_scrapers if s.NAME == "camshowarchives")
    failed = 0
    try:
        t0 = time.time()
        hit = scraper.probe(user)
        if not hit:
            print(f"FAIL live probe: no hit for {user} (Cloudflare? see warnings above)")
            return 1
        print(f"probe: {hit.url} entry_count={hit.entry_count}")
        vids = dl.enumerate_custom(scraper, hit, user)
        items = [scraper._items[int(v.video_id)] for v in vids]
        incomplete = [(i.postid, missing_fields(i)) for i in items if missing_fields(i)]
        print(f"run 1: {len(items)} items in {time.time() - t0:.0f}s, "
              f"{len(incomplete)} with empty fields")
        if items:
            print("  sample:", json.dumps(items[0].deferred_payload()))
            hosts = {}
            for i in items:
                hosts[i.host] = hosts.get(i.host, 0) + 1
            print("  hosts:", hosts)
        if not items or incomplete:
            failed += 1
            print(f"FAIL live items: {incomplete[:5]}")
        new, counts = dl.filter_new(user, vids)
        outcomes = {}
        for v in new:
            st = dl._download_custom_video(v)[0]
            outcomes[st] = outcomes.get(st, 0) + 1
        print(f"run 1 download stage: {counts} -> {outcomes}; "
              f"deferred.json holds {len(dl.deferred.data)}")
        if outcomes.get("skip", 0) != len(new):
            failed += 1
            print("FAIL: not every new item was deferred")

        dl2 = ud.UniversalDownloader(cfg, reg, log)     # fresh process state, same output dir
        s2 = next(s for s in dl2.custom_scrapers if s.NAME == "camshowarchives")
        hit2 = s2.probe(user)
        vids2 = dl2.enumerate_custom(s2, hit2, user) if hit2 else []
        new2, counts2 = dl2.filter_new(user, vids2)
        print(f"run 2: scanned {len(vids2)} -> {counts2}")
        if not vids2 or new2:
            failed += 1
            print("FAIL: re-run produced new items" if new2 else "FAIL: re-run listed nothing")
        else:
            print("PASS live dry run")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return failed


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", metavar="USERNAME")
    a = ap.parse_args()
    n = run_offline()
    if a.live:
        n += run_live(a.live)
    print("ALL PASS" if not n else f"{n} FAILED")
    sys.exit(1 if n else 0)
