# Scanner coverage gaps overnight (Nov 25–26, 2026)

The scanner process did not crash (supervisor + scanner stayed up). Logs show the computer itself was paused/asleep between hourly dashboard wakes, so the 60s price loop and 30s pool scan only ran in short bursts.

Observed gaps in `logs/scanner.log` (UTC; CT = UTC-6):

- 03:24:50 -> 03:31:54  (7.1m)
- 03:39:42 -> 04:19:46  (40.1m)  # resumes at first hourly refresh ~10:19 PM CT
- 04:26:54 -> 05:20:47  (53.9m)
- 05:33:32 -> 06:13:51  (40.3m)
- 06:15:53 -> 07:16:33  (60.7m)
- 07:19:18 -> 08:16:07  (56.8m)
- 08:19:18 -> 09:15:09  (55.9m)
- 09:17:11 -> 10:15:26  (58.2m)  # 3:17 AM CT -> 4:15 AM CT; hourly refresh flagged stall

At 10:16 UTC (4:16 AM CT) the scanner was healthy again: sleeping in its normal tick, writing prices and scanning pools. A restart would not fix the sleep. Morning review should treat overnight counts as burst-sampled, not continuous 60s coverage.
