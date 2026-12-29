# Page-local Blood apply in a 10,000-file working folder

The [20 paired runs](apply-gateway-0.7.3.json) alternated the pinned 0.7.3
Blood helper (`b4013ba`) and the page-local candidate (`b7dfca3`) on fresh,
identical synthetic projects. Both used the same Mac sync code. A 1 KiB local
save ran through a guarded `Sync.once` pass, a loopback gateway and a local APFS
store. The fixture checked the peer's bytes and every local file after each
run. It seeded and verified the initial 10,000 files before timing.

| Phase | 0.7.3 p50 / p95 | Candidate p50 / p95 |
| --- | ---: | ---: |
| First edit, full sync pass | 791.894 / 887.356 ms | **346.924 / 392.426 ms** |
| First edit, native Blood apply | 515.035 / 584.204 ms | **65.245 / 90.132 ms** |
| First edit, folder scan | 63.242 / 73.268 ms | 62.733 / 70.560 ms |
| First edit, ledger rows | 30.968 / 33.907 ms | 30.919 / 32.536 ms |
| First edit, tree refresh | 76.621 / 83.921 ms | 74.548 / 83.347 ms |
| Second edit, full sync pass | 376.244 / 459.262 ms | 365.966 / 414.256 ms |

The first edit changed 38 metadata page IDs and performed 41 logical object
PUTs on 0.7.3. The candidate changed one page and performed four PUTs. The
next edit changed one page and performed four PUTs on both builds. Thus the
first-edit p50 reduction of 56.2% comes primarily from retaining untouched
page IDs; it does not remove the full project scan or tree refresh. A native
apply timer is nested inside the commit acknowledgment, which is itself inside
publication. The phase timings must not be summed.

This is a local gateway benchmark. It excludes fixture setup, hydration, the
local save, desktop poll delay, WAN/R2 latency and another machine observing
the commit. It does not establish native-speed cross-machine publication or
video editor performance.

The smallest follow-up is to cache the pinned root descriptor's `st_dev` once
per `Folder.scan`: the current scan asks `fstat(self.root)` for each of its
10,101 entries. The descriptor cannot change devices while it remains open.
Measure that change against the same fixture and retain nested-mount rejection
tests before merging it. A larger next step is a revision-bound small-file
receipt that supplies the new content ID so the writer need not fetch the
entire 1.6 MiB tree immediately after its own commit. That protocol change
needs lost-ack, peer-race and crash tests before it can replace the current
pinned refresh.
